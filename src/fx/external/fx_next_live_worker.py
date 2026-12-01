"""fx-next 原引擎「長駐」工作端（實盤並軌 P2，只記不送）。在獨立 venv 裡跑；**不得** import 本機 ``fx``。

PYTHONPATH 只含上游 ``<fx-next>/src``，所以這裡的 ``fx`` 是 fx-next 的套件（與 fx_next_backend_worker.py 同一規矩）。

計算路徑＝上游影子盤的實時運作路徑 ``fx.core.engine.live``：``make_bars``（拒 2024 年前分鐘）→ ``run_version``
（品種檔、增補檔、概念庫以參數傳入，成本檔次 normal，每次由上線交易日重跑到 T）。上游 ``run_version`` 只回傳
持倉／掛單的摘要（沒有止盈、沒有加倉腿），所以在它運行期間暫時包住引擎的觀察掛鉤 ``fx_engine._live_observe``
（上游為影子盤留的只讀掛鉤），多抓一份原物件，用完即還原；不改任何計算或輸出，上游原始碼一字不動。

協議：stdin／stdout 每行一個 JSON。stdout 只給協議用（引擎的 print 一律改去 stderr）。
請求 {"op": ..., ...}；回覆 {"ok": true, ...} 或 {"ok": false, "code": ..., "error": ...}，出錯後照常等下一個請求。

op：
- hello：版本資訊（上游 REVISION、引擎代碼雜湊、Python）與 venv 已裝套件對上游 requirements.lock 的自查 lock_check。
- init：{pipeline, rule_path, version, symbol, npz_path} 載入規則與分鐘陣列（t_minutes + 9 個價格欄）。
- append：{pipeline, t: [...], prices: {欄: [...]}} 追加分鐘（必須嚴格遞增）。
- evaluate：{pipeline, through, go_live, load_start, expect_rows} 用 t ≤ through 的分鐘由上線日重跑。
  除持倉（含加倉腿、各止盈的觸發價）外，另回：每個部位的入場來源 origin（掛單成交的那一筆：落單時刻）、規則裡
  全部止盈 exit_targets 與已完成的 done、之後的加倉 pyramid_next；待成交的入場掛單 entry_orders（各附「若在掛單價
  成交，止損與各止盈離成交價多遠」的成交計劃 fill）或表達不了的原因 entry_orders_unmappable。這些都只讀引擎狀態
  （在 "end" 觀察點、K 線快取還在時算），成交來源靠暫時包住 _try_entry／_fill_pending 記下回傳的部位，計算一律不變。
- drop：{pipeline}；shutdown。
"""
import json
import os
import sys
import time
import traceback
from datetime import date
from decimal import Decimal
from pathlib import Path

PRICE_FIELDS = ("bid_open", "bid_high", "bid_low", "bid_close",
                "ask_open", "ask_high", "ask_low", "ask_close", "volume")
TARGET_KINDS = ("partial", "target_r", "target_level", "target_distance", "target_atr")
_STATE = {}


class WorkerError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _num(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return str(value)
    return repr(float(value))


def _hello(_req):
    import fx
    from fx.core.engine import fx_rules

    pkg = Path(fx.__file__).resolve().parent
    if not pkg.joinpath("core", "engine", "fx_engine.py").is_file():
        raise WorkerError("WRONG_PACKAGE", "PYTHONPATH 上的 fx 不是 fx-next 套件")
    rev = pkg / "REVISION"
    code_sha, _ = fx_rules.module_sha256()
    return {"revision": rev.read_text(encoding="utf-8").strip() if rev.is_file() else None,
            "engine_code_sha256": code_sha, "engine_code": fx_rules.code_version_text(code_sha),
            "python": sys.version.split()[0], "pid": os.getpid(),
            "lock_check": lock_check(pkg.parent.parent / "requirements.lock")}


def _marker_true(marker: str):
    """鎖定檔的環境條件：只認 ``python_version <比較> "x.y"``；其他條件 ⟹ None（判讀不了）。"""
    import operator
    import re
    m = re.fullmatch(r'\s*python_version\s*(<=|>=|==|!=|<|>)\s*["\']([0-9.]+)["\']\s*', marker)
    if not m:
        return None
    ops = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "==": operator.eq,
           "!=": operator.ne}
    want = tuple(int(x) for x in m.group(2).split("."))
    return ops[m.group(1)](sys.version_info[:len(want)], want)


def lock_check(path) -> dict:
    """venv 已裝套件（importlib.metadata）逐項對 requirements.lock 的 name==version。缺檔、缺套件、版本不同、
    條件判讀不了 ⟹ ok false 並列出原因（lane 據此暫停該管道）。"""
    from importlib import metadata
    path = Path(path)
    if not path.is_file():
        return {"ok": False, "checked": 0, "problems": [f"找不到 {path.name}"]}
    problems, checked = [], 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        spec, _, marker = line.partition(";")
        if marker.strip():
            applies = _marker_true(marker)
            if applies is None:
                problems.append(f"判讀不了的條件：{line}")
                continue
            if not applies:
                continue
        name, sep, want = spec.strip().partition("==")
        name, want = name.strip(), want.strip()
        if not sep or not name or not want:
            problems.append(f"不是精確版本：{line}")
            continue
        checked += 1
        try:
            got = metadata.version(name)
        except metadata.PackageNotFoundError:
            problems.append(f"{name} 未安裝（鎖定 {want}）")
            continue
        if got != want:
            problems.append(f"{name} 已裝 {got}，鎖定 {want}")
    return {"ok": not problems, "checked": checked, "problems": problems}


def _init(req):
    import numpy as np

    from fx.core.engine import fx_spec, live

    pid = req["pipeline"]
    rule_path = Path(req["rule_path"]).resolve()
    version_rule = live.load_rule(rule_path, req["version"])
    if live.conversion_symbol(req["symbol"]) is not None:
        raise WorkerError("CROSS_UNSUPPORTED", f"{req['symbol']} 需要換算腿（交叉盤），P2 不支援")
    data = np.load(req["npz_path"])
    t = data["t_minutes"].astype("int64")
    if t.size and np.any(np.diff(t) <= 0):
        raise WorkerError("BAD_ARRAY", "分鐘不是嚴格遞增")
    prices = {name: data[name].astype("float64") for name in PRICE_FIELDS}
    _STATE[pid] = {"t": t, "prices": prices, "rule": version_rule, "version": req["version"],
                   "symbol": req["symbol"], "rule_sha256": fx_spec.rules_sha256(rule_path)}
    return {"rows": int(t.size), "last": int(t[-1]) if t.size else None,
            "rule_sha256": _STATE[pid]["rule_sha256"], "family": version_rule.get("family")}


def _pipeline(req):
    state = _STATE.get(req.get("pipeline"))
    if state is None:
        raise WorkerError("NOT_INITIALISED", "管道尚未載入（需先 init）")
    return state


def _append(req):
    import numpy as np

    state = _pipeline(req)
    t_new = np.asarray(req["t"], dtype="int64")
    if t_new.size:
        if np.any(np.diff(t_new) <= 0) or (state["t"].size and t_new[0] <= state["t"][-1]):
            raise WorkerError("BAD_ARRAY", "追加的分鐘不是嚴格遞增")
        state["t"] = np.concatenate([state["t"], t_new])
        for name in PRICE_FIELDS:
            state["prices"][name] = np.concatenate(
                [state["prices"][name], np.asarray(req["prices"][name], dtype="float64")])
    return {"rows": int(state["t"].size), "last": int(state["t"][-1]) if state["t"].size else None}


def _targets(runner, pos):
    out = []
    for kind in TARGET_KINDS:
        for index in runner.exit_index.get(kind, []):
            if index in pos.done:
                continue
            spec = runner.exits[index]
            if kind in ("target_level", "target_distance", "target_atr"):
                trigger = pos.target_levels.get(index)
            else:
                trigger = runner._trigger_price(pos, spec)
            out.append({"kind": kind, "index": int(index), "fraction": _num(spec.get("fraction", 1.0)),
                        "trigger": _num(trigger)})
    return out


def _position(runner, pos, extra=None):
    state = getattr(pos, "pyr_state", None) or {}
    legs = [lg for lg in (getattr(pos, "pyr_legs", None) or []) if not lg.closed]
    extra = extra or {}
    out = {
        "side": pos.side, "entry_min": int(pos.entry_min), "entry_price": _num(pos.entry_f),
        "stop": _num(pos.stop), "initial_stop": _num(pos.initial_stop), "one_r": _num(pos.one_r_f),
        "remaining": str(pos.remaining), "seq": int(getattr(pos, "seq", 1) or 1),
        "concurrency": int(getattr(pos, "concurrency", 1) or 1), "no_stop": bool(getattr(pos, "no_stop", False)),
        "pyr_size": _num(getattr(pos, "pyr_size", 1.0)), "exits_done": len(pos.exits),
        "targets": _targets(runner, pos),
        "exit_targets": [{"kind": k, "index": int(i), "fraction": _num(runner.exits[i].get("fraction", 1.0))}
                         for k in TARGET_KINDS for i in runner.exit_index.get(k, [])],
        "done": sorted(int(i) for i in pos.done),
        "pyramid_add_pending": bool(state.get("pending_fill")),
        "legs": [_position(runner, lg, {"origin": {"kind": "pyramid_" + str((runner.pyramid or {}).get("fill"))}})
                 for lg in legs],
    }
    # 掛單成交（入場掛單、加倉）的來源與下一次加倉（實盤並軌：掛單／加倉的表達）。只在有值時才加鍵。
    for key in ("origin", "pyramid_next"):
        if extra.get(key) is not None:
            out[key] = extra[key]
    return out


def _order(order):
    return {"side": order.side, "price": _num(order.price), "signal_time": str(order.signal_time),
            "signal_min": int(order.signal_min), "active_from": int(order.active_from),
            "cancel_from": int(order.cancel_from), "expiry_from": int(order.expiry_from)}


# ── 掛單的表達（實盤並軌：掛單、分批止盈、加倉）────────────────────
# 引擎在成交那一分鐘才按成交價算止損與目標。下面只「讀」引擎狀態，按引擎同一算法回答：若在某價成交，止損與各目標
# 離成交價多遠；只有距離在掛單當下就確定的類型才回答（其餘回 unsupported，由驅動端整份標 invalid）。
DISTANCE_STOPS = ("fixed_distance", "atr_multiple", "percent")


class _Unsupported(Exception):
    pass


def _atr_at(runner, cutoff, length, timeframe, method):
    """與引擎 _atr_before 同一算法，但以「成交分鐘」cutoff 取（不需要該分鐘已在數據裡）。"""
    import bisect

    from fx.core.engine import fx_components_t268
    from fx.core.engine.fx_engine import atr_of

    if timeframe == "M1":
        raise _Unsupported("ATR 用 M1（每分鐘都變），掛單當下無法確定")
    if method == "wilder":
        ends = runner._timeframe_ends(timeframe)
        count = (bisect.bisect_right(ends, cutoff) if timeframe in fx_components_t268.DAILY_LIKE
                 else bisect.bisect_left(ends, cutoff))
        return runner._atr_wilder_at(timeframe, count, int(length))
    completed = runner._closed_bars(int(cutoff), int(length) + 1, timeframe, False)
    return None if completed is None else atr_of(completed, int(length))


def _fill_plan(runner, side, ref, cutoff):
    """若在 ref 價（cutoff 分鐘或之後、下一根判定 K 線收盤之前）成交：{stop_distance, targets, atr_timeframes}；
    引擎會拒絕這筆入場 ⟹ {"skip": 原因}；距離掛單當下不能確定 ⟹ _Unsupported。"""
    from fx.core.engine.fx_engine import ticks_between

    stop = runner.stop
    kind = stop["type"]
    tfs = []
    if kind not in DISTANCE_STOPS:
        raise _Unsupported(f"止蝕類型 {kind} 要在成交那一分鐘才算得出")
    if kind == "fixed_distance":
        dist = runner._unit_distance(stop["value"], stop.get("unit"))
    elif kind == "percent":
        dist = float(ref) * float(stop["value"]) / 100.0
    else:
        tf = str(stop["timeframe"])
        value = _atr_at(runner, cutoff, stop.get("length", 14), tf, stop.get("atr_method"))
        if value is None:
            return {"skip": "ATR 未形成（引擎不入場）"}
        dist = float(stop["k"]) * float(value)
        tfs.append(tf)
    multiple = stop.get("min_cost_multiple")
    if multiple is not None and dist > 0:
        dist = max(dist, float(multiple) * float(runner.cost.round_trip_cost_price()))
    if not dist > 0:
        return {"skip": "止蝕距離不是正數（引擎不入場）"}
    minimum = runner._min_stop_distance()
    if minimum is not None and dist < minimum:
        return {"skip": "止蝕距離小於原文的最短距離（引擎不入場）"}
    need = runner._broker_min_stop_ticks()
    if need > 0 and ticks_between(dist, runner._tick_size()) < need:
        return {"skip": "止蝕距離小於經紀商最小止蝕距離（引擎不入場）"}
    targets = []
    for tkind in TARGET_KINDS:
        for index in runner.exit_index.get(tkind, []):
            spec = runner.exits[index]
            if tkind in ("partial", "target_r"):
                tdist = (float(spec["k"]) if "k" in spec else float(spec["at_r"])) * dist
            elif tkind == "target_distance":
                tdist = runner._unit_distance(spec["value"], spec.get("unit"))
            elif tkind == "target_atr":
                tf = str(spec["timeframe"])
                value = _atr_at(runner, cutoff, spec.get("length", 14), tf, spec.get("atr_method"))
                if value is None or value <= 0:
                    return {"skip": "波幅目標的 ATR 未形成（引擎不入場）"}
                tdist = float(spec["k"]) * float(value)
                tfs.append(tf)
            else:
                raise _Unsupported("結構目標（target_level）要在成交那一分鐘才算得出")
            if not tdist > 0:
                return {"skip": "目標不在有利一側（引擎不入場）"}
            targets.append({"kind": tkind, "index": int(index), "fraction": _num(spec.get("fraction", 1.0)),
                            "distance": _num(tdist)})
    min_rr = runner.limits.get("min_reward_risk")
    if min_rr is not None:
        finals = [t for t in targets if t["kind"] != "partial"]
        if finals and min(float(t["distance"]) for t in finals) < float(min_rr) * dist:
            return {"skip": "盈虧比不足（引擎不入場）"}
    return {"stop_distance": _num(dist), "targets": targets, "atr_timeframes": sorted(set(tfs))}


def _plan_or_reason(runner, side, ref, cutoff):
    try:
        return _fill_plan(runner, side, ref, cutoff)
    except _Unsupported as exc:
        return {"unsupported": str(exc)}


def _day_of(runner, minute):
    import bisect

    if not getattr(runner, "_day_list", None):
        runner._build_day_list()
    days = runner._day_list
    starts = [runner.time.day_start_min(d) for d in days]
    k = bisect.bisect_right(starts, int(minute)) - 1
    if k < 0 or int(minute) >= runner.time.day_end_min(days[k]):
        return None
    return days[k]


def _plan_for(runner, day):
    from fx.core.engine import fx_engine

    if day is None:
        return None
    try:
        return runner._make_plan(day)
    except fx_engine._SkipDay:
        return None


def _entry_blockers(runner):
    """掛單類入場裡，引擎在觸價那一分鐘才判、券商掛單表達不了的設定。"""
    out = []
    if runner.side_filters["long"] or runner.side_filters["short"]:
        out.append("附加條件（filters）在觸價那一分鐘求值")
    if runner.cancel_price_exprs or runner.entry.get("cancel_ref"):
        out.append("撤單條件（cancel_ref）逐分鐘判斷")
    if getattr(runner, "component_gate", None) is not None:
        out.append("組件引用逐分鐘判斷")
    if runner.news is not None:
        out.append("新聞窗口")
    if runner.pause_after_losses:
        out.append("連虧暫停")
    if runner.cooldown_bars > 0:
        out.append("入場冷卻")
    if runner.max_open > 1:
        out.append("多筆同時持倉")
    if runner.evaluate_gate is not None:
        out.append("定頻評估閘門")
    return out


def _entries_in_day(runner, day, trades_rows, positions):
    if day is None:
        return 0, set()
    start, end = runner.time.day_start_min(day), runner.time.day_end_min(day)
    sides, n = set(), 0
    for row in trades_rows:
        m = int(row["entry_min"])
        if start <= m < end:
            n += 1
            sides.add(row["side"])
    for pos in positions:
        if start <= int(pos.entry_min) < end:
            n += 1
            sides.add(pos.side)
    return n, sides


def _pending_entries(runner, through, positions, closed):
    """數據結尾之後仍在等成交的入場掛單：[{side, type, price, basis_min, active_from, cancel_from, oco, fill}]，
    或 (None, 原因)（表達不了）。closed：已平倉交易的 (入場分鐘, 方向)。"""
    kind = runner.entry["type"]
    nxt = int(through) + 1
    out = []
    if kind in ("bar_stop_order", "bar_limit_order"):
        if not runner.pending:
            return out, None
        blockers = _entry_blockers(runner)
        if str(runner.bar_tf).upper() == "D1":
            blockers.append("D1 K 線掛單的成交窗口按成交當日判")
        if blockers:
            return None, "掛單入場用了" + "、".join(blockers) + "，券商掛單表達不了"
        day = _day_of(runner, nxt)
        n, _ = _entries_in_day(runner, day, closed, [])
        if positions or not runner._can_enter(n):
            return out, None                     # 有持倉或當日入場數已滿：引擎不會成交這些掛單
        enb = getattr(runner, "entry_not_before_min", None)
        for order in runner.pending:
            if enb is not None and int(order.signal_min) + 1 < enb:
                continue                         # 上線前落的單：引擎到上線時刻即作廢
            if nxt >= int(order.cancel_from):
                continue
            out.append({"side": order.side, "type": "limit" if runner.limit_mode else "stop",
                        "price": float(order.price), "basis_min": int(order.signal_min),
                        "active_from": int(order.active_from), "cancel_from": int(order.cancel_from),
                        "oco": True, "fill": _plan_or_reason(runner, order.side, float(order.price), nxt)})
        return out, None
    if kind not in ("stop_order", "limit_order"):
        return out, None
    blockers = _entry_blockers(runner)
    if runner.rearm != "never":
        blockers.append(f"再入場 rearm={runner.rearm}")
    day = _day_of(runner, nxt)
    plan = _plan_for(runner, day)
    if plan is None or positions:
        return out, None
    enb = getattr(runner, "entry_not_before_min", None)
    if enb is not None and int(plan.entry_from) < enb:
        return out, None                         # 上線當日、窗口早於上線時刻：引擎當日不成交
    until = [runner.time.day_end_min(day)]
    if plan.entry_until is not None:
        until.append(int(plan.entry_until))
    if runner.mode != "multi_day":
        until.append(int(plan.scan_end) + 1)
    cancel_from = min(until)
    if nxt >= cancel_from:
        return out, None
    n, sides = _entries_in_day(runner, day, closed, [])
    if not runner._can_enter(n):
        return out, None
    oco = bool(runner.entry.get("oco", True))
    if blockers and any(lv is not None and ok for lv, ok in ((plan.long_level, plan.allow_long),
                                                            (plan.short_level, plan.allow_short))):
        return None, "掛單入場用了" + "、".join(blockers) + "，券商掛單表達不了"
    for side, level, allowed in (("long", plan.long_level, plan.allow_long), ("short", plan.short_level,
                                                                                plan.allow_short)):
        if not allowed or level is None:
            continue
        if n and (oco or side in sides):         # rearm never：當日已入場 ⟹ 不再武裝
            continue
        out.append({"side": side, "type": "stop" if kind == "stop_order" else "limit", "price": float(level),
                    "basis_min": int(plan.entry_from), "active_from": int(plan.entry_from),
                    "cancel_from": int(cancel_from), "oco": oco,
                    "fill": _plan_or_reason(runner, side, float(level), nxt)})
    return out, None


def _pyramid_next(runner, pos, through):
    """主倉之後的加倉：觸價成交（stop_order）的各次掛單價（餘下的加倉次數全部列出），或已觸發、下一分鐘開市成交
    （next_open）的那一次。返回列表（可空）。"""
    from fx.core.engine import fx_components_t268

    cfg = runner.pyramid
    st = getattr(pos, "pyr_state", None)
    if cfg is None or st is None:
        return []
    nxt = int(through) + 1
    day = _day_of(runner, nxt)
    plan = _plan_for(runner, day)
    if not runner._pyr_add_window_ok(pos, nxt, plan, day):
        return []
    seq = len(pos.pyr_legs or []) + 2
    long = pos.side == "long"
    members = [pos] + [lg for lg in pos.pyr_legs if not lg.closed]
    rows = [(1.0, pos.entry_f, pos.stop)] + [(lg.pyr_size, lg.entry_f, lg.stop) for lg in pos.pyr_legs if not lg.closed]
    best = max(m.stop for m in members) if long else min(m.stop for m in members)
    if st.get("pending_fill"):
        k = int(runner.bars.n) - 1               # 開市價未知：以最後一分鐘的成交方向收市價估
        plans = [("next_open", None, float(runner.bars.ac[k]) if long else float(runner.bars.bc[k]))]
    else:
        if cfg["fill"] != "stop_order" or st.get("step") is None:
            return []
        plans, ref = [], st["ref"]
        for n in range(st["adds"] + 1, int(cfg["max_adds"]) + 1):
            if cfg["ref"] == "initial":
                level = fx_components_t268.pyramid_level(pos.side, pos.entry_f, st["step"], n)
            else:                                # 假設前一次剛好在掛單價成交（跳空成交 ⟹ 下一份目標改價）
                level = fx_components_t268.pyramid_level(pos.side, ref, st["step"], 1)
                ref = level
            plans.append(("stop_order", level, level))
    out = []
    for n, (mode, price, ref) in enumerate(plans):
        fill = _plan_or_reason(runner, pos.side, float(ref), nxt)
        item = {"mode": mode, "seq": int(seq + n), "price": _num(price), "est_price": _num(ref),
                "size": _num(cfg["size"]), "stop_mode": cfg["stop_mode"],
                "expire_min": None if pos.expiry_min is None else int(pos.expiry_min), "best_stop": _num(best),
                "fill": fill}
        out.append(item)
        if "stop_distance" not in fill:
            break                                # 這一次不加（或表達不了）：之後的次序都不確定
        d = float(fill["stop_distance"])
        leg_stop = float(ref) - d if long else float(ref) + d
        rows.append((float(cfg["size"]), float(ref), leg_stop))
        cap = cfg.get("max_total_risk_r")
        if cap is not None and fx_components_t268.open_risk_r(pos.side, rows, pos.one_r_f) > float(cap) + 1e-12:
            item["fill"] = {"skip": "加倉會超過全組風險上限（引擎不加倉）"}
            break
        if cfg["stop_mode"] == "unified":            # 引擎加倉後把全組止蝕統一到最有利者
            best = max(best, leg_stop) if long else min(best, leg_stop)
            rows = [(sz, e, max(s_, best) if long else min(s_, best)) for sz, e, s_ in rows]
    return out


def _evaluate(req):
    from fx.core.engine import fx_engine, live

    state = _pipeline(req)
    import numpy as np

    if req.get("expect_rows") is not None and int(req["expect_rows"]) != int(state["t"].size):
        raise WorkerError("ROWS_MISMATCH", f"工作端有 {state['t'].size} 根，驅動端以為有 {req['expect_rows']} 根")
    through, go_live = int(req["through"]), int(req["go_live"])
    k = int(np.searchsorted(state["t"], through, side="right"))
    if k == 0 or int(state["t"][k - 1]) != through:
        raise WorkerError("THROUGH_MISSING", "處理至的分鐘不在已載入的數據裡")
    bars = live.make_bars(state["t"][:k], {name: arr[:k] for name, arr in state["prices"].items()})
    window = live.trading_window(go_live, through)
    captured = {"positions": [], "runner": None, "entries": ([], None), "pyramid": {}, "error": None}
    original = fx_engine._live_observe
    # 入場來源（掛單成交的那一筆，leg_id 要與掛單時相同）：只包住兩個成交函數、記下回傳的部位，不改任何計算。
    origins = {}
    Runner = fx_engine.RuleRunner
    orig_try, orig_fill = Runner._try_entry, Runner._fill_pending

    def try_entry(self, i, plan, *args, **kwargs):
        pos, side = orig_try(self, i, plan, *args, **kwargs)
        if pos is not None and self.entry["type"] in ("stop_order", "limit_order"):
            origins[id(pos)] = {"kind": "level", "basis_min": int(plan.entry_from)}
        return pos, side

    def fill_pending(self, *args, **kwargs):
        before = list(self.pending)
        pos, entries = orig_fill(self, *args, **kwargs)
        if pos is not None:
            order = next((o for o in before if o.row.get("結果") == fx_engine.ORDER_FILLED), None)
            if order is not None:
                origins[id(pos)] = {"kind": "bar", "basis_min": int(order.signal_min)}
        return pos, entries

    def spy(runner, kind, obj):
        if kind == "dropped":
            captured["positions"].append(obj)
        elif kind == "end":
            captured["runner"] = runner
            try:                                 # 掛單與下一次加倉：要在 K 線快取還在時算
                closed = [{"entry_min": int(t.entry_min), "side": t.side} for t in obj.trades]
                captured["entries"] = _pending_entries(runner, through, captured["positions"], closed)
                for pos in captured["positions"]:
                    captured["pyramid"][id(pos)] = _pyramid_next(runner, pos, through)
            except Exception as exc:             # 讀不出 ⟹ 驅動端整份 invalid（不猜）
                captured["error"] = f"{type(exc).__name__}: {exc}"
        return original(runner, kind, obj)

    started = time.monotonic()
    fx_engine._live_observe = spy
    Runner._try_entry, Runner._fill_pending = try_entry, fill_pending
    try:
        run = live.run_version(state["rule"], state["version"], state["symbol"], bars, start=window["start"],
                               end=window["end"], load_start=date.fromisoformat(req["load_start"]))
    finally:
        fx_engine._live_observe = original
        Runner._try_entry, Runner._fill_pending = orig_try, orig_fill
        live.clear_bar_caches(bars)
    elapsed = time.monotonic() - started
    runner = captured["runner"]
    if runner is None:
        raise WorkerError("NO_RUNNER", "引擎沒有回報結束狀態")
    if len(captured["positions"]) != len(run["open_positions"]):
        raise WorkerError("OBSERVER_MISMATCH", "觀察到的持倉數與上游摘要不同")
    from fx.core.engine import fx_engine as fe
    entries, entry_reason = captured["entries"]
    return {
        "through": through, "window": {k_: v.isoformat() for k_, v in window.items()},
        "trades": run["trades"], "columns": list(fe.TRADE_COLUMNS),
        "positions": [_position(runner, p, {"origin": origins.get(id(p), {"kind": "market"}),
                                            "pyramid_next": captured["pyramid"].get(id(p)) or None})
                      for p in captured["positions"]],
        "entry_orders": entries, "entry_orders_unmappable": entry_reason, "plan_error": captured["error"],
        "entry_type": str(runner.entry["type"]),
        "positions_summary": run["open_positions"],
        "pending": [_order(o) for o in list(getattr(runner, "pending", []) or [])],
        "pending_summary": run["pending_orders"],
        "order_type": "limit" if getattr(runner, "limit_mode", False) else "stop",
        "stop_close_confirm": bool(getattr(runner, "has_stop_close_confirm", False)),
        "engine_gap": bool(run["engine_gap"]), "expr_errors": run["expr_errors"],
        "diagnostics": run["diagnostics"], "engine_code": run["engine_code"],
        "engine_s": round(elapsed, 4),
    }


def _drop(req):
    _STATE.pop(req.get("pipeline"), None)
    return {}


OPS = {"hello": _hello, "init": _init, "append": _append, "evaluate": _evaluate, "drop": _drop}


def main():
    proto = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr                       # 引擎的 print 不得混進協議
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
            op = req.get("op")
            if op == "shutdown":
                proto.write(json.dumps({"ok": True}) + "\n")
                return 0
            if op not in OPS:
                raise WorkerError("UNKNOWN_OP", f"未知請求 {op!r}")
            reply = {"ok": True, **OPS[op](req)}
        except WorkerError as exc:
            reply = {"ok": False, "code": exc.code, "error": str(exc)}
        except Exception as exc:  # 清楚回報：類別＋訊息；traceback 去 stderr
            traceback.print_exc()
            reply = {"ok": False, "code": getattr(exc, "code", type(exc).__name__),
                     "error": f"{type(exc).__name__}: {exc}"}
        proto.write(json.dumps(reply, ensure_ascii=False, allow_nan=False) + "\n")
        proto.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
