"""python -m fx strategy verify：動態查實現（截斷、重跑、成交、參數兩端）。

只查對錯，不看成績：不輸出盈虧、勝率之類的數字，只給筆數和通過與否；不往 runs/ 寫任何東西。
默認區間在調參段內；保留段由 run_backtest 的守衛擋住（verify 從不傳 HoldoutPass）。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

import pandas as pd

from .freeze import VERIFY_NAME
from .sheet import SHEET_NAME, param_range, parse
from .sizing import (DEFAULT, BaseSizing, SizingError, effective_sizing, receipt_sizing_issue, sheet_sizing,
                     sizing_description, sizing_record)

DEFAULT_START = "2019-01-01"
DEFAULT_END = "2019-07-01"
N_CUTS = 6
N_OPEN_CUTS = 4
CUT_SEED = 20261111
REASONS = {"stop": "止損", "both_stop": "同根止損止盈都碰到（按止損）", "target": "止盈",
           "signal_close": "策略平倉", "end_of_data": "數據結束強平", "balance_depleted": "模擬餘額耗盡，結清餘倉"}


class VerifyRefused(Exception):
    pass


def _utc(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


@dataclass
class RunSetup:
    code: str
    cls: type
    symbol: str
    timeframe: str
    spec: dict
    start: pd.Timestamp
    end: pd.Timestamp
    warm: pd.Timestamp
    m1: pd.DataFrame
    kwargs: dict
    sizing_requirement: BaseSizing | None
    warmup_warning: str = ""

    @property
    def sizing_source(self) -> str:
        return self.sizing_requirement.source if self.sizing_requirement else DEFAULT


def tune_range(start=None, end=None, segments: dict | None = None) -> tuple[pd.Timestamp, pd.Timestamp]:
    """校驗與抽查用的區間：必須整段落在調參段內（系統 prompt：verify 只在調參段的數據上跑）。"""
    from ..backtest.segments import default_segments, overlaps_holdout, segment_range
    segs = default_segments() if segments is None else segments
    s, e = _utc(start or DEFAULT_START), _utc(end or DEFAULT_END)
    if not s < e:
        raise VerifyRefused("起始日期須早於結束日期")
    if overlaps_holdout(segs, s, e):
        raise VerifyRefused(f"區間 {s.date()} ~ {e.date()} 觸及保留段；校驗和抽查不能用保留段")
    t0, t1 = segment_range(segs, "tune")
    if s < t0 or (t1 is not None and e > t1):
        raise VerifyRefused(f"區間須在調參段（{t0.date()} ~ {t1.date() if t1 else '…'}）之內")
    return s, e


def _frozen_warmup(code_dir, start, end):
    """重現完全相同的凍結校驗時，沿用產生成交指紋的那段預載。"""
    from .freeze import current_hashes, read_freeze, same_range
    current = (read_freeze(code_dir) or {}).get("current") or {}
    span = current.get("data_range") or {}
    if (current.get("trades_sha256") and span.get("warmup_from")
            and same_range(span, {"start": start.isoformat(), "end": end.isoformat()})
            and current_hashes(code_dir) == (current.get("sheet_sha256"), current.get("code_sha256"))):
        warm = _utc(span["warmup_from"])
        if warm <= start:
            return warm
    return None


def prepare(code_dir: Path, start=None, end=None, *, m1: pd.DataFrame | None = None,
            segments: dict | None = None, spec: dict | None = None, replay_frozen=False) -> RunSetup:
    """讀規則單上的品種、判定週期，加載策略類，讀 M1（含暖機段）。m1/spec 只供測試注入。"""
    from ..backtest import CostModel
    from ..data import config, store
    from ..strategies.loader import StrategyLoadError, load_class

    code_dir = Path(code_dir)
    sh = parse(code_dir / SHEET_NAME)
    symbol, tf = sh.info_value("品種"), sh.info_value("判定週期")
    s, e = tune_range(start, end, segments)
    try:
        cls = load_class(code_dir)
    except StrategyLoadError as ex:
        raise VerifyRefused(str(ex)) from None
    st = config.settings()
    bt = st["backtest"]
    spec = config.symbol(symbol) if spec is None else spec
    try:
        required = sheet_sizing(sh, spec=spec)
    except SizingError as exc:
        raise VerifyRefused(str(exc)) from None
    from .warmup import resolve
    pinned = _frozen_warmup(code_dir, s, e) if replay_frozen else None
    warm = pinned
    warning = ""
    if warm is None:
        plan = resolve(code_dir, s, bt["warmup_days"], data_dir=config.data_dir(), symbol=symbol,
                       sheet=sh, m1=m1)
        warm = s - pd.Timedelta(days=plan.days)
        warning = plan.warning
    if m1 is None:
        last = e - pd.Timedelta(minutes=1)
        m1 = store.read_m1(config.data_dir(), symbol, years=range(warm.year, last.year + 1))
        if m1.empty:
            raise VerifyRefused(f"{symbol} 在 {warm.year}–{last.year} 年沒有 M1 數據")
    m1 = m1[(m1["time"] >= warm) & (m1["time"] + pd.Timedelta(minutes=1) <= e)].reset_index(drop=True)
    if m1.empty:
        raise VerifyRefused("區間內沒有 M1 數據")
    if pinned is not None:
        history = m1.loc[m1["time"] < s, ["time"]]
        check = resolve(code_dir, s, 0, data_dir=config.data_dir(), symbol=symbol, sheet=sh, m1=history)
        if check.missing:
            warning = "本次重現凍結時的暖機區間。" + check.warning
    floor = bt.get("spread_floor_pips", {}).get(symbol)
    kwargs = dict(symbol=symbol, spec=spec, timeframe=tf, start=s, end=e,
                  cost=CostModel(bt["cost_model"], bt.get("spread_pips"), bt.get("slippage_pips", 0.0),
                                 commission_usd_per_lot=bt.get("commission_usd_per_lot", 0.0),
                                 trade_through_pips=bt.get("trade_through_pips", 0.0),
                                 spread_floor_pips=floor),
                  sizing=effective_sizing(required, bt),
                  initial_balance=bt["initial_balance"], segments=segments)
    return RunSetup(code_dir.name, cls, symbol, tf, spec, s, e, warm, m1, kwargs, required, warning)


def cut_points(m1: pd.DataFrame, tf: str, start: pd.Timestamp, end: pd.Timestamp,
               trades: list[dict] | None = None, seed: int = CUT_SEED,
               orders: list[dict] | None = None) -> list[pd.Timestamp]:
    """截斷點：N_CUTS 個均勻點，加上按成交挑的持倉中與待成交的點（有成交時）。

    均勻點交替取「判定 K 線收盤當刻」「其前一分鐘」「其後一分鐘」「任意一根 M1」。
    有成交時另外（按固定種子挑至多 N_OPEN_CUTS 筆）：
    - 持倉中：入場成交之後第一次判定的時刻；若那時已出場，改取入場成交的下一分鐘。
      截斷於 T 時引擎已處理完 time < T 的 M1，故 T 落在 [入場 + 1 分鐘, 出場時刻] 內就是持倉中。
    - 待成交：入場信號時刻本身（判定已發出開倉指令、成交要等下一根 M1）。
    用了新能力時另外（各至多 N_OPEN_CUTS 個，同一種子）：
    - 部分平倉之後仍持倉：部分平倉成交那根 M1 的下一分鐘（不晚於最後出場）。
    - 掛單掛著尚未成交：掛單生效那根 M1 的下一分鐘（掛單在那之後才結束的）。
    """
    from ..data.resample import resample
    inside = m1[(m1["time"] >= start)]
    # M1 is already the engine's native bar series; its exact UTC close is
    # one minute after each open. The generic resampler only accepts larger TFs.
    ct = (inside["time"] + pd.Timedelta(minutes=1) if tf == "M1"
          else resample(inside, tf)["close_time"])
    ct = ct[(ct > start) & (ct < end)].reset_index(drop=True)
    times = inside["time"].reset_index(drop=True)
    one = pd.Timedelta(minutes=1)
    out = []
    for k in range(N_CUTS):
        f = (k + 1) / (N_CUTS + 1)
        if k % 2 == 1 or ct.empty:
            out.append(_utc(times.iloc[int(f * (len(times) - 1))]) + pd.Timedelta(seconds=0))
        else:
            c = _utc(ct.iloc[int(f * (len(ct) - 1))])
            out.append([c, c - one, c + one][(k // 2) % 3])
    if trades:
        import numpy as np
        rng = np.random.default_rng(seed)
        pool = [t for t in trades if t["exit_reason"] != "end_of_data"] or list(trades)
        idx = sorted(rng.choice(len(pool), min(N_OPEN_CUTS, len(pool)), replace=False))
        ct_ns = ct.map(_utc)
        for i in idx:
            t = pool[int(i)]
            ent, ex = _utc(t["entry_time"]), _utc(t["exit_time"])
            later = ct_ns[ct_ns >= ent + one]
            T = _utc(later.iloc[0]) if len(later) and _utc(later.iloc[0]) <= ex else ent + one
            if T <= ex:
                out.append(T)
        sig = _utc(pool[int(idx[0])]["signal_time"])
        if start < sig < end:
            out.append(sig)
        part = [_utc(x["time"]) + one for t in trades for x in (t.get("partial_exits") or ())
                if _utc(x["time"]) + one <= _utc(t["exit_time"])]
        out += _pick(rng, part)
    if orders:
        import numpy as np
        rng2 = np.random.default_rng(seed + 1)
        work = [_utc(o["placed_time"]) + one for o in orders if _utc(o["end_time"]) > _utc(o["placed_time"]) + one]
        out += [T for T in _pick(rng2, work) if start < T < end]
    return sorted(set(out))


def _pick(rng, xs: list) -> list:
    if len(xs) <= N_OPEN_CUTS:
        return list(xs)
    return [xs[int(i)] for i in sorted(rng.choice(len(xs), N_OPEN_CUTS, replace=False))]


def _jsonable_trades(res):
    """成交指紋的原文：成交 + 被拒指令；用了掛單時再加掛單記錄（沒用時與加掛單之前逐字相同）。"""
    from ..backtest.ledger import _jsonable
    obj = {"trades": res.trades, "rejects": res.rejects}
    if getattr(res, "orders", None):
        obj["orders"] = res.orders
    return json.dumps(_jsonable(obj), sort_keys=True)


def param_ranges(code_dir: Path) -> dict:
    sh = parse(Path(code_dir) / SHEET_NAME)
    out = {}
    for p in sh.params:
        r = param_range(p)
        if r is not None:
            out[p.name] = r
    return out


def verify(code_dir: Path, start=None, end=None, *, m1=None, segments=None, spec=None,
           lint_report=None, progress=None) -> dict:
    from ..backtest import run_backtest
    from ..backtest.truncation import check_truncation
    from .freeze import (SIMULATION_FILE, changed_deps, confirm_deps, effective_deps, read_freeze,
                         same_range, simulation_unverified, verification_deps_sha256)
    from .lint import lint

    verify_started = perf_counter()
    timings = {}

    def emit(message):
        if progress is None:
            print(message, flush=True)
        else:
            progress(message)

    def start_phase(name):
        emit(f"PROGRESS phase=verify stage={name} event=start")
        return perf_counter()

    def end_phase(name, started):
        elapsed = perf_counter() - started
        timings[name] = elapsed
        emit(f"PROGRESS phase=verify stage={name} event=end elapsed_seconds={elapsed:.3f}")

    code_dir = Path(code_dir)
    phase = start_phase("lint")
    rep = lint_report or lint(code_dir)
    end_phase("lint", phase)
    if rep.errors:
        raise VerifyRefused(f"lint 有 {len(rep.errors)} 個錯誤，先改掉再校驗（python -m fx strategy lint {code_dir.name}）")
    if not rep.has_code:
        raise VerifyRefused("還沒有 strategy.py")
    deps = verification_deps_sha256()
    phase = start_phase("prepare")
    rs = prepare(code_dir, start, end, m1=m1, segments=segments, spec=spec, replay_frozen=True)
    if rs.warmup_warning:
        emit(rs.warmup_warning)
    end_phase("prepare", phase)
    checks = []

    def add(name, passed, detail):
        checks.append({"name": name, "passed": bool(passed), "detail": detail})
        emit(f"  {'通過' if passed else '不通過'}：{name}——{detail}")

    emit(f"校驗 {rs.code}：{rs.symbol} {rs.timeframe}，{rs.start.date()} ~ {rs.end.date()}（不含）")

    # 參數兩端
    phase = start_phase("parameter_checks")
    ranges = param_ranges(code_dir)
    bad, n_try = [], 0
    for name, (lo, hi) in ranges.items():
        for v in dict.fromkeys((lo, hi)):            # 「固定」的參數兩端相同，只構造一次
            n_try += 1
            try:
                rs.cls(**{name: v})
            except Exception as e:
                bad.append(f"{name}={v}：{type(e).__name__}: {e}")
    add("參數表每個參數取允許範圍兩端都能構造策略", not bad,
        f"全部 {len(ranges)} 個參數、{n_try} 種取值都正常" if not bad else "；".join(bad))

    # 越界被拒（系統 prompt 第二條：構造時檢查取值在允許範圍內）
    slack = []
    for name, (lo, hi) in ranges.items():
        if isinstance(lo, bool):
            invalid = (0, 1) if lo != hi else (0, 1, not lo)
        else:
            step = 1 if isinstance(lo, int) and isinstance(hi, int) else max(abs(hi - lo) * 0.01, abs(hi) * 0.01, 1e-6)
            invalid = (lo - step, hi + step)
        for v in invalid:
            try:
                rs.cls(**{name: v})
                slack.append(f"{name}={v}")
            except Exception:
                pass
    add("超出允許範圍的參數在構造時被拒絕", not slack,
        "全部被拒" if not slack else "沒有被拒：" + "、".join(slack))
    end_phase("parameter_checks", phase)

    # 建立第一遍結果，再按成交選定截斷點；第二遍重跑同時記錄截斷基線快照，
    # 讓截斷檢查重用它，避免為完整歷史再額外跑第三遍。
    phase = start_phase("full_run_1")
    strategy_a = rs.cls()
    res_a = run_backtest(rs.m1, strategy_a, **rs.kwargs)
    cot_a = strategy_a.cot_evidence(include_actions=True) if callable(
        getattr(strategy_a, "cot_evidence", None)) else None
    end_phase("full_run_1", phase)
    phase = start_phase("cut_points")
    cuts = cut_points(rs.m1, rs.timeframe, rs.start, rs.end, trades=res_a.trades, orders=res_a.orders)
    end_phase("cut_points", phase)
    phase = start_phase("full_run_2")
    strategy_b = rs.cls()
    res_b = run_backtest(rs.m1, strategy_b, snapshots=cuts, **rs.kwargs)
    cot_b = strategy_b.cot_evidence(include_actions=True) if callable(
        getattr(strategy_b, "cot_evidence", None)) else None
    end_phase("full_run_2", phase)
    same = _jsonable_trades(res_a) == _jsonable_trades(res_b) and res_a.final_state == res_b.final_state
    add("重跑兩次成交逐筆相同", same,
        f"兩次都是 {len(res_a.trades)} 筆成交、{len(res_a.rejects)} 條被拒指令" if same
        else f"第一次 {len(res_a.trades)} 筆、第二次 {len(res_b.trades)} 筆，或逐筆內容不同")
    if cot_a is not None or cot_b is not None:
        from ..data.cot_context import validate_cot_evidence
        from ..stratgen.freeze import read_freeze
        frozen_binding = ((read_freeze(code_dir) or {}).get("current") or {}).get("cot_binding")
        from ..genflow import state as gen_state
        state = gen_state.read(code_dir) or {}
        source_binding = ((state.get("source_capture") or {}).get("cot_binding")
                          or (state.get("origin") or {}).get("cot_binding"))
        binding = frozen_binding or source_binding
        cot_ok = (isinstance(cot_a, dict) and isinstance(cot_b, dict)
                  and cot_a.get("decision_count", 0) > 0
                  and cot_a.get("decision_count") == cot_b.get("decision_count")
                  and cot_a.get("decision_chain_sha256") == cot_b.get("decision_chain_sha256")
                  and cot_a.get("manifest_sha256") == cot_b.get("manifest_sha256")
                  and cot_a.get("requirements_sha256") == cot_b.get("requirements_sha256")
                  and validate_cot_evidence(cot_a, binding, require_actions=True)
                  and validate_cot_evidence(cot_b, binding, require_actions=True))
        add("所有策略決策均使用核准 COT 且重跑證據一致", cot_ok,
            f"兩次完整運行各記錄 {cot_a.get('decision_count', 0) if isinstance(cot_a, dict) else 0} 個逐決策 COT 使用，"
            + ("manifest、契約及使用摘要一致" if cot_ok else "核准資料使用摘要缺失或重跑不一致"))

    # 截斷測試
    n_open = n_pending = n_partial = n_order = None
    truncation_timings = {}
    phase = start_phase("truncation")
    try:
        tkw = {k: v for k, v in rs.kwargs.items() if k != "end"}     # m1 已截在區間終點
        trep = check_truncation(rs.cls, rs.m1, cuts, full_result=res_b, progress=emit,
                                timings=truncation_timings, **tkw)
        n_open = sum(1 for r in trep.values() if r["open"])
        n_pending = sum(1 for r in trep.values() if r["pending"])
        n_partial = sum(1 for r in trep.values() if r.get("partial"))
        n_order = sum(1 for r in trep.values() if r.get("order"))
        warn = "！！沒有一個截斷點切在持倉中，持倉中的狀態沒被驗到。" if n_open == 0 and res_a.trades else ""
        has_part = any(t.get("partial_exits") for t in res_a.trades)
        if has_part and not n_partial:
            warn += "！！有部分平倉，但沒有截斷點切在部分平倉之後仍持倉時。"
        if res_a.orders and not n_order:
            warn += "！！有掛單，但沒有截斷點切在掛單掛著時。"
        extra = ((f"、{n_partial} 個切在部分平倉之後仍持倉時" if has_part else "")
                 + (f"、{n_order} 個切在掛單掛著尚未成交時" if res_a.orders else ""))
        add("截斷測試", True, f"{warn}{len(cuts)} 個截斷點全部一致（其中 {n_open} 個切在持倉中、"
                          f"{n_pending} 個切在入場信號已出而尚未成交時{extra}）")
        trunc_detail = [{"cut": str(T), **r} for T, r in trep.items()]
    except AssertionError as e:
        add("截斷測試", False, str(e))
        trunc_detail = []
    timings["truncation"] = perf_counter() - phase
    emit(f"PROGRESS phase=verify stage=truncation event=end elapsed_seconds={timings['truncation']:.3f}")

    # 成交與凍結時相同：文件沒改、區間相同，而成交變了 ⟹ 策略依賴的系統代碼（指標、取整、引擎）改了
    from .sheet import CODE_NAME, file_sha256, sheet_sha256
    trades_sha = hashlib.sha256(_jsonable_trades(res_a).encode()).hexdigest()
    rng = {"start": rs.start.isoformat(), "end": rs.end.isoformat()}
    cur = ((read_freeze(code_dir) or {}).get("current") or {})
    sizing = sizing_record(rs.kwargs["sizing"])
    if deps != verification_deps_sha256():
        raise VerifyRefused("校驗期間回測規則已變更，請重新 verify")
    confirm = None
    if (cur.get("trades_sha256") and cur.get("sheet_sha256") == sheet_sha256(code_dir / SHEET_NAME)
            and cur.get("code_sha256") == file_sha256(code_dir / CODE_NAME) and same_range(cur.get("data_range"), rng)):
        ok = cur["trades_sha256"] == trades_sha
        same_sizing = ("verification_sizing" not in cur
                       or receipt_sizing_issue(rs.sizing_requirement, cur, expected=sizing) is None)
        prior = effective_deps(cur)
        dc = changed_deps(prior, deps)
        if simulation_unverified(prior):
            dc.append(SIMULATION_FILE)
        add("成交與凍結時相同", ok,
            f"與凍結 v{cur.get('version')} 時逐筆相同" + ("（本次校驗全部通過後會確認依賴指紋）" if dc and same_sizing else "") if ok
            else f"規則單和 strategy.py 都沒改，成交卻與凍結 v{cur.get('version')} 時不同；"
                 f"變更或缺少指紋的依賴：{'、'.join(dc) or '未查到可解釋差異的依賴'}。須升版本重新校驗、凍結")
        if "verification_sizing" in cur:
            add("校驗基礎倉位與凍結時相同", same_sizing,
                f"凍結時 {cur['verification_sizing']}，此次 {sizing}")
        if ok and same_sizing and dc:
            confirm = dc

    n = len(res_a.trades)
    zero = n == 0
    add("試跑成交數", True, f"{n} 筆成交" if not zero else "0 筆成交（資訊；不影響通過）")
    longs = sum(1 for t in res_a.trades if t["direction"] == "long")
    reasons = sorted({t["exit_reason"] for t in res_a.trades})
    record = {
        "code": rs.code, "version": rep.version,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sheet_sha256": sheet_sha256(code_dir / SHEET_NAME), "code_sha256": file_sha256(code_dir / CODE_NAME),
        "symbol": rs.symbol, "timeframe": rs.timeframe,
        "verification_sizing": sizing, "verification_sizing_source": rs.sizing_source,
        "data_range": {"start": rs.start.isoformat(), "end": rs.end.isoformat(),
                       "warmup_from": rs.warm.isoformat(), "m1_rows": len(rs.m1)},
        "warmup_warning": rs.warmup_warning,
        "n_trades": n, "n_long": longs, "n_short": n - longs, "exit_reasons": reasons,
        "n_rejects": len(res_a.rejects), "zero_trades_need_review": zero,
        "truncation_cuts": trunc_detail, "truncation_open_cuts": n_open, "truncation_pending_cuts": n_pending,
        "truncation_no_open_cut_warning": bool(n_open == 0 and n),
        "truncation_partial_cuts": n_partial, "truncation_order_cuts": n_order,
        "n_orders": len(res_a.orders), "n_partial_exits": sum(len(t.get("partial_exits") or ()) for t in res_a.trades),
        "trades_sha256": trades_sha, "deps": deps,
        "cot_evidence": cot_a,
        "checks": checks, "passed": all(c["passed"] for c in checks),
        "truncation_cut_count": len(cuts), "truncation_cut_timings": truncation_timings,
        "timings_seconds": {**timings, "total_before_record_write": perf_counter() - verify_started},
    }
    phase = start_phase("write_record")
    (code_dir / VERIFY_NAME).write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    timings["write_record"] = perf_counter() - phase
    record["timings_seconds"]["write_record"] = timings["write_record"]
    record["timings_seconds"]["total"] = perf_counter() - verify_started
    (code_dir / VERIFY_NAME).write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    emit(f"PROGRESS phase=verify stage=write_record event=end elapsed_seconds={timings['write_record']:.3f}")
    if confirm and record["passed"]:
        # 出口：全部校驗通過、成交與凍結時逐筆相同 ⟹ 把現在的系統代碼指紋記為「已確認」，版本不動
        confirm_deps(code_dir, record, changed=confirm)
        record["deps_confirmed"] = confirm
    return record


def render(record: dict) -> str:
    out = []
    if record.get("warmup_warning"):
        out.append(record["warmup_warning"])
    if record.get("verification_sizing"):
        source = record.get("verification_sizing_source")
        out.append(f"校驗基礎倉位為{sizing_description(record['verification_sizing'])}" + (f"（{source}）。" if source else "。"))
    if record.get("truncation_no_open_cut_warning"):
        out.append("！！截斷測試沒有一個截斷點切在持倉中：持倉中的狀態沒被驗到。")
    if record.get("deps_confirmed"):
        out.append(f"凍結後改過的系統代碼（{'、'.join(record['deps_confirmed'])}）不影響這段成交，"
                   f"已在 凍結.json 記為確認過的系統代碼指紋（版本不變）。")
    out.append(f"結論：{'全部通過' if record['passed'] else '不通過'}。共 {record['n_trades']} 筆成交"
               f"（多 {record['n_long']}、空 {record['n_short']}），出場原因：{'、'.join(REASONS.get(r, r) for r in record['exit_reasons']) or '無'}。")
    out.append("（verify 只查對錯，不顯示盈虧、勝率等成績。）")
    return "\n".join(out)
