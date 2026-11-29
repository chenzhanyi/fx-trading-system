"""fx-next 原引擎「長駐」工作端（實盤並軌 P2，只記不送）。在獨立 venv 裡跑；**不得** import 本機 ``fx``。

PYTHONPATH 只含上游 ``<fx-next>/src``，所以這裡的 ``fx`` 是 fx-next 的套件（與 fx_next_backend_worker.py 同一規矩）。

計算路徑＝上游影子盤的實時運作路徑 ``fx.core.engine.live``：``make_bars``（拒 2024 年前分鐘）→ ``run_version``
（品種檔、增補檔、概念庫以參數傳入，成本檔次 normal，每次由上線交易日重跑到 T）。上游 ``run_version`` 只回傳
持倉／掛單的摘要（沒有止盈、沒有加倉腿），所以在它運行期間暫時包住引擎的觀察掛鉤 ``fx_engine._live_observe``
（上游為影子盤留的只讀掛鉤），多抓一份原物件，用完即還原；不改任何計算或輸出，上游原始碼一字不動。

協議：stdin／stdout 每行一個 JSON。stdout 只給協議用（引擎的 print 一律改去 stderr）。
請求 {"op": ..., ...}；回覆 {"ok": true, ...} 或 {"ok": false, "code": ..., "error": ...}，出錯後照常等下一個請求。

op：
- hello：版本資訊（上游 REVISION、引擎代碼雜湊、Python）。
- init：{pipeline, rule_path, version, symbol, npz_path} 載入規則與分鐘陣列（t_minutes + 9 個價格欄）。
- append：{pipeline, t: [...], prices: {欄: [...]}} 追加分鐘（必須嚴格遞增）。
- evaluate：{pipeline, through, go_live, load_start, expect_rows} 用 t ≤ through 的分鐘由上線日重跑。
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
            "python": sys.version.split()[0], "pid": os.getpid()}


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


def _position(runner, pos):
    state = getattr(pos, "pyr_state", None) or {}
    legs = [lg for lg in (getattr(pos, "pyr_legs", None) or []) if not lg.closed]
    return {
        "side": pos.side, "entry_min": int(pos.entry_min), "entry_price": _num(pos.entry_f),
        "stop": _num(pos.stop), "initial_stop": _num(pos.initial_stop), "one_r": _num(pos.one_r_f),
        "remaining": str(pos.remaining), "seq": int(getattr(pos, "seq", 1) or 1),
        "concurrency": int(getattr(pos, "concurrency", 1) or 1), "no_stop": bool(getattr(pos, "no_stop", False)),
        "pyr_size": _num(getattr(pos, "pyr_size", 1.0)), "exits_done": len(pos.exits),
        "targets": _targets(runner, pos),
        "pyramid_add_pending": bool(state.get("pending_fill")),
        "legs": [_position(runner, lg) for lg in legs],
    }


def _order(order):
    return {"side": order.side, "price": _num(order.price), "signal_time": str(order.signal_time),
            "signal_min": int(order.signal_min), "active_from": int(order.active_from),
            "cancel_from": int(order.cancel_from), "expiry_from": int(order.expiry_from)}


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
    captured = {"positions": [], "runner": None}
    original = fx_engine._live_observe

    def spy(runner, kind, obj):
        if kind == "dropped":
            captured["positions"].append(obj)
        elif kind == "end":
            captured["runner"] = runner
        return original(runner, kind, obj)

    started = time.monotonic()
    fx_engine._live_observe = spy
    try:
        run = live.run_version(state["rule"], state["version"], state["symbol"], bars, start=window["start"],
                               end=window["end"], load_start=date.fromisoformat(req["load_start"]))
    finally:
        fx_engine._live_observe = original
        live.clear_bar_caches(bars)
    elapsed = time.monotonic() - started
    runner = captured["runner"]
    if runner is None:
        raise WorkerError("NO_RUNNER", "引擎沒有回報結束狀態")
    if len(captured["positions"]) != len(run["open_positions"]):
        raise WorkerError("OBSERVER_MISMATCH", "觀察到的持倉數與上游摘要不同")
    from fx.core.engine import fx_engine as fe
    return {
        "through": through, "window": {k_: v.isoformat() for k_, v in window.items()},
        "trades": run["trades"], "columns": list(fe.TRADE_COLUMNS),
        "positions": [_position(runner, p) for p in captured["positions"]],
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
