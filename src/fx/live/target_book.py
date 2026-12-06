"""目標持倉單（設計草案 2026-11-29 第五節）：每條策略在每根判定 K 線收盤後發布的「完整應有狀態」。

一份目標持倉單說的是「這條策略此刻應該持有什麼」，不是「做什麼動作」。網關（P3）拿它與該策略名下的
實際持倉比對補差，所以重送同一份是零差異（冪等），崩潰後重新發布即可接續。

本模組只有三樣東西，與引擎無關（fx-next 的生產者 P2 出同一種格式）：
- 格式與嚴格校驗 ``validate``：任何一處不合即拒（fail closed），不修補、不猜；
- 規範編碼 ``encode_book``：排序鍵、緊湊分隔、拒 NaN/Inf；``intent_sha256`` 只覆蓋「意圖」欄位，
  同一意圖在不同判定根重發時雜湊相同；
- 我方引擎的推導 ``derive_native``：由 ``ForwardExecution.snapshot()``（或其 JSON 形式）算出目標。

我方引擎的推導規則（對照 src/fx/backtest/engine.py 的 _decide / _fill_pending / _fill_order）：
- 引擎在判定根收盤時只「登記」指令（``pending``），在下一根 M1 開盤才成交。目標描述的是策略在
  最近一次判定之後「想要」的狀態，所以 pending 的意圖要先套上去：
  * open（市價開倉）⟹ 出現一個待入場的部位（手數待定 ``lots=None``），並撤掉生效中的掛單（引擎以
    "replaced" 結束它）；
  * modify ⟹ 同一部位換止損／止盈；``clear_target`` ⟹ 止盈為 None；
  * close（fraction=1）⟹ 部位消失；分批平倉按引擎同一算法（手數步長向下取整；不足最小手 ⟹ 引擎拒、
    部位不變；剩餘不足最小手 ⟹ 整筆全平）；
  * PlaceOrder（快照裡 kind 是 stop/limit，被指令自身的 kind 欄覆蓋了 "order"）⟹ 新掛單，替換舊掛單；
  * cancel ⟹ 掛單消失。
- 引擎在成交時才能發現的拒絕（止損落在成交價錯誤一側、手數低於最小手、改單止損無效被忽略）屬於
  執行結果，不是意圖；目標照意圖寫，成交後的下一份目標會反映實際狀態。
- 快照與引擎語義不符（持倉與掛單並存、pending 與持倉狀態矛盾、pending 的信號時刻不是最近判定根、
  未知的指令種類）⟹ 整份標為 invalid（positions/pending 皆為 None），附原因，不猜。

leg_id：我方引擎同一時刻至多一個部位。部位用其 trade_id（``t<n>``）；尚未成交的入場（pending open、
生效中或待生效的掛單）用「若成交將得到的 trade_id」= n_closed + 1。這樣掛單成交後變成部位時 leg_id
不變，網關看到的是同一 leg 從掛單變持倉，而不是撤一張、開一張。格式允許將來多 leg。
"""
from __future__ import annotations

import hashlib
import json
import math
import re

import pandas as pd

from ..backtest.costs import floor_lots
from ..backtest.ledger import _jsonable

SCHEMA = "fx.target_book"
SCHEMA_VERSION = 1
ENGINES = ("native", "fx_next")
SIDES = ("long", "short")
ORDER_TYPES = ("limit", "stop")

TOP_KEYS = frozenset({
    "schema", "schema_version", "strategy_id", "engine", "engine_version", "strategy_fingerprint",
    "pipeline", "seq", "as_of_bar", "valid_until", "decision_timeframe", "status", "invalid_reason",
    "positions", "pending", "risk_basis", "shadow", "intent_sha256", "recorded_at"})
# 意圖：網關比對補差只看這些；判定根、序號、記錄時刻、影子帳戶數字都不算意圖。
INTENT_KEYS = ("schema", "schema_version", "strategy_id", "engine", "engine_version", "pipeline",
               "status", "invalid_reason", "positions", "pending")
POSITION_KEYS = frozenset({"leg_id", "symbol", "side", "state", "lots", "stop", "target", "entry_time",
                           "entry_price", "risk_basis"})
POSITION_RISK_KEYS = frozenset({"size_factor", "entry_lots", "remaining_fraction", "entry_stop_distance_pips",
                                "stop_distance_pips"})
PENDING_KEYS = frozenset({"leg_id", "symbol", "side", "type", "price", "lots", "stop", "target", "expiry",
                          "order_ref", "risk_basis"})
PENDING_RISK_KEYS = frozenset({"size_factor", "stop_distance_pips"})
# 可選鍵（實盤並軌：掛單、分批止盈、加倉的表達；沒有用到這些能力的目標一個鍵都不多，意圖雜湊不變）：
# - anchor {stop_distance, target_distance}：止損／止盈是相對「實際成交價」的價格距離（null ⟹ 該項用絕對價）；
#   網關見到券商成交價後按同一距離重錨（風險距離不變）。
# - tranche {group, fraction, index}：分批止盈的一段（同 group 的各段合起來是一個部位；fraction 佔初始倉；
#   index＝規則裡的出場索引，餘段為 null）。
# - parent：金字塔加倉腿所屬的主倉 leg_id。
# - oco（掛單）：入場掛單互斥——同一份目標裡任一 oco 掛單成交，其他 oco 掛單作廢。
# - active_from（掛單）：引擎在這個時刻才開始讓它成交（UTC ISO）；之前不掛。
POSITION_OPTIONAL = frozenset({"anchor", "tranche", "parent"})
PENDING_OPTIONAL = frozenset({"anchor", "tranche", "parent", "oco", "active_from"})
EXPIRY_KEYS = frozenset({"expire_at", "bars_left"})
RISK_KEYS = frozenset({"sizing", "initial_balance", "pip_size", "contract_size", "lot_step", "min_lot"})
SIZING_KEYS = frozenset({"mode", "lots", "risk_pct"})
SHADOW_KEYS = frozenset({"balance", "equity", "n_closed", "n_decisions", "as_of"})
FINGERPRINT_KEYS = frozenset({"code_sha256", "sheet_sha256"})

HEX64 = re.compile(r"[0-9a-f]{64}")
NATIVE_STRATEGY_ID = re.compile(r"[a-z][a-z0-9_]{0,47}:v[1-9][0-9]*")
STRATEGY_ID = re.compile(r"[^\s:]+(:[^\s:]+)*:v?[0-9A-Za-z._-]+")
PIPELINE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
LEG_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
TIMEFRAME = re.compile(r"(M1|M5|M15|M30|H1|H4|D1|W1|MN1)")


class TargetBookError(ValueError):
    """目標持倉單不合格式。``problems`` 列出每一處。"""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("目標持倉單不合格式：" + "；".join(self.problems))


# ── 編碼 ───────────────────────────────────────────────
def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def intent_sha256(book: dict) -> str:
    return hashlib.sha256(_canonical({k: book.get(k) for k in INTENT_KEYS}).encode("utf-8")).hexdigest()


def encode_book(book: dict) -> str:
    """校驗後的規範 JSON（單行，不含換行）。"""
    validate(book)
    return _canonical(book)


def decode_book(line: str) -> dict:
    book = json.loads(line)
    validate(book)
    return book


def iso_utc(value) -> str:
    t = pd.Timestamp(value)
    if t.tzinfo is None:
        raise ValueError(f"時刻必須帶時區：{value!r}")
    return t.tz_convert("UTC").isoformat()


# ── 校驗 ───────────────────────────────────────────────
def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _pos_num(v) -> bool:
    return _num(v) and v > 0


def _time(v) -> pd.Timestamp | None:
    if not isinstance(v, str):
        return None
    try:
        t = pd.Timestamp(v)
    except (ValueError, TypeError):
        return None
    if t.tzinfo is None or t.utcoffset() != pd.Timedelta(0) or t.isoformat() != v:
        return None
    return t


def _keys(obj, expected, where, problems, optional=frozenset()) -> bool:
    if not isinstance(obj, dict):
        problems.append(f"{where} 必須是物件")
        return False
    missing, extra = expected - obj.keys(), obj.keys() - expected - optional
    if missing:
        problems.append(f"{where} 缺欄位 {sorted(missing)}")
    if extra:
        problems.append(f"{where} 有未知欄位 {sorted(extra)}")
    return not missing


def _check_optional(rb, where, problems):
    a = rb.get("anchor")
    if "anchor" in rb and _keys(a, frozenset({"stop_distance", "target_distance"}), f"{where}.anchor", problems):
        if all(a[k] is None for k in a):
            problems.append(f"{where}.anchor 至少要有一項距離")
        for k in ("stop_distance", "target_distance"):
            if a[k] is not None and not _pos_num(a[k]):
                problems.append(f"{where}.anchor.{k} 必須是正數或 null")
    t = rb.get("tranche")
    if "tranche" in rb and _keys(t, frozenset({"group", "fraction", "index"}), f"{where}.tranche", problems):
        if not isinstance(t["group"], str) or not LEG_ID.fullmatch(t["group"]):
            problems.append(f"{where}.tranche.group 不合法")
        if not (_pos_num(t["fraction"]) and t["fraction"] <= 1):
            problems.append(f"{where}.tranche.fraction 必須在 (0, 1]")
        if t["index"] is not None and (isinstance(t["index"], bool) or not isinstance(t["index"], int)
                                       or t["index"] < 0):
            problems.append(f"{where}.tranche.index 必須是非負整數或 null")
    if "parent" in rb and (not isinstance(rb["parent"], str) or not LEG_ID.fullmatch(rb["parent"])):
        problems.append(f"{where}.parent 不合法")
    if "oco" in rb and not isinstance(rb["oco"], bool):
        problems.append(f"{where}.oco 必須是 true/false")
    if "active_from" in rb and _time(rb["active_from"]) is None:
        problems.append(f"{where}.active_from 必須是 UTC ISO 時刻")


def _check_leg_common(leg, where, problems):
    if not isinstance(leg["leg_id"], str) or not LEG_ID.fullmatch(leg["leg_id"]):
        problems.append(f"{where}.leg_id 不合法")
    if not isinstance(leg["symbol"], str) or not re.fullmatch(r"[A-Z0-9._]{3,20}", leg["symbol"]):
        problems.append(f"{where}.symbol 不合法")
    if leg["side"] not in SIDES:
        problems.append(f"{where}.side 只能是 long/short")
    if leg["lots"] is not None and not _pos_num(leg["lots"]):
        problems.append(f"{where}.lots 必須是正數或 null（待定手數）")
    if not _pos_num(leg["stop"]):
        problems.append(f"{where}.stop 必須是正的有限數（每個部位與掛單都必須有止損；0 = 撤掉止損，不許）")
    if leg["target"] is not None and not _pos_num(leg["target"]):
        problems.append(f"{where}.target 必須是正的有限數或 null")


def _size_factor_ok(value, engine) -> bool:
    # 我方引擎：倉位比例 (0, 1]；fx-next：金字塔加倉腿是初始倉的倍數（上游限 (0, 5]），只要求正數。
    return _pos_num(value) and (engine == "fx_next" or value <= 1)


def _check_position(leg, where, problems, engine="native"):
    if not _keys(leg, POSITION_KEYS, where, problems):
        return
    _check_leg_common(leg, where, problems)
    rb = leg["risk_basis"]
    if _keys(rb, POSITION_RISK_KEYS, f"{where}.risk_basis", problems, POSITION_OPTIONAL):
        _check_optional(rb, f"{where}.risk_basis", problems)
        if not _size_factor_ok(rb["size_factor"], engine):
            problems.append(f"{where}.risk_basis.size_factor 不合法（我方 (0, 1]；fx-next 須為正數）")
        if not (_pos_num(rb["remaining_fraction"]) and rb["remaining_fraction"] <= 1):
            problems.append(f"{where}.risk_basis.remaining_fraction 必須在 (0, 1]")
        for k in ("entry_lots", "entry_stop_distance_pips"):
            if rb[k] is not None and not _pos_num(rb[k]):
                problems.append(f"{where}.risk_basis.{k} 必須是正數或 null")
        if rb["stop_distance_pips"] is not None and not _num(rb["stop_distance_pips"]):
            problems.append(f"{where}.risk_basis.stop_distance_pips 必須是有限數或 null")
    state = leg["state"]
    if state == "open":
        # fx-next 引擎以 R 計、不定手數（實際手數由 P4 風控按 risk_basis 計算）⟹ 允許 lots=None。
        if (leg["lots"] is None and engine != "fx_next") or not _pos_num(leg["entry_price"]) \
                or _time(leg["entry_time"]) is None:
            problems.append(f"{where} 已持有的部位必須有手數（fx-next 可為 null）、入場價、入場時刻")
        elif _keys(rb, POSITION_RISK_KEYS, f"{where}.risk_basis", [], POSITION_OPTIONAL) \
                and rb["entry_lots"] is not None \
                and leg["lots"] is not None and leg["lots"] > rb["entry_lots"] + 1e-9:
            problems.append(f"{where}.lots 不能大於 entry_lots")
    elif state == "entering":
        if leg["entry_price"] is not None or leg["entry_time"] is not None:
            problems.append(f"{where} 待入場的部位不能有入場價或入場時刻")
    else:
        problems.append(f"{where}.state 只能是 open/entering")


def _check_pending(leg, where, problems, engine="native"):
    if not _keys(leg, PENDING_KEYS, where, problems):
        return
    _check_leg_common(leg, where, problems)
    if leg["type"] not in ORDER_TYPES:
        problems.append(f"{where}.type 只能是 limit/stop")
    if not _pos_num(leg["price"]):
        problems.append(f"{where}.price 必須是正數")
    elif _num(leg["stop"]) and leg["side"] in SIDES:
        d = 1 if leg["side"] == "long" else -1
        if (leg["stop"] - leg["price"]) * d >= 0:
            problems.append(f"{where}.stop 不在掛單價的虧損一側")
        if leg["target"] is not None and _num(leg["target"]) and (leg["target"] - leg["price"]) * d <= 0:
            problems.append(f"{where}.target 不在掛單價的盈利一側")
    ex = leg["expiry"]
    if _keys(ex, EXPIRY_KEYS, f"{where}.expiry", problems):
        if ex["expire_at"] is not None and _time(ex["expire_at"]) is None:
            problems.append(f"{where}.expiry.expire_at 必須是 UTC ISO 時刻或 null")
        b = ex["bars_left"]
        if b is not None and (isinstance(b, bool) or not isinstance(b, int) or b < 0):
            problems.append(f"{where}.expiry.bars_left 必須是非負整數或 null")
    ref = leg["order_ref"]
    if ref is not None and (isinstance(ref, bool) or not isinstance(ref, int) or ref < 1):
        problems.append(f"{where}.order_ref 必須是正整數或 null")
    rb = leg["risk_basis"]
    if _keys(rb, PENDING_RISK_KEYS, f"{where}.risk_basis", problems, PENDING_OPTIONAL):
        _check_optional(rb, f"{where}.risk_basis", problems)
        if not _size_factor_ok(rb["size_factor"], engine):
            problems.append(f"{where}.risk_basis.size_factor 不合法（我方 (0, 1]；fx-next 須為正數）")
        if rb["stop_distance_pips"] is not None and not _pos_num(rb["stop_distance_pips"]):
            problems.append(f"{where}.risk_basis.stop_distance_pips 必須是正數或 null")


def validate(book) -> None:
    """不合即拋 TargetBookError（列出全部問題）。"""
    problems: list[str] = []
    if not _keys(book, TOP_KEYS, "目標持倉單", problems):
        raise TargetBookError(problems)
    if book["schema"] != SCHEMA or book["schema_version"] != SCHEMA_VERSION \
            or isinstance(book["schema_version"], bool):
        problems.append(f"schema 必須是 {SCHEMA} v{SCHEMA_VERSION}")
    engine = book["engine"]
    if engine not in ENGINES:
        problems.append("engine 只能是 native/fx_next")
    sid = book["strategy_id"]
    if not isinstance(sid, str) or not STRATEGY_ID.fullmatch(sid) \
            or (engine == "native" and not NATIVE_STRATEGY_ID.fullmatch(sid)):
        problems.append("strategy_id 不合法（我方須為 代號:v版本）")
    ev = book["engine_version"]
    if not isinstance(ev, str) or not ev or (engine == "native" and not HEX64.fullmatch(ev)):
        problems.append("engine_version 不合法（我方須為 deps 組合 sha256）")
    fp = book["strategy_fingerprint"]
    if engine == "native" or fp is not None:
        if _keys(fp, FINGERPRINT_KEYS, "strategy_fingerprint", problems):
            if not all(isinstance(fp[k], str) and HEX64.fullmatch(fp[k]) for k in FINGERPRINT_KEYS):
                problems.append("strategy_fingerprint 必須是 sha256")
    if not isinstance(book["pipeline"], str) or not PIPELINE_ID.fullmatch(book["pipeline"]):
        problems.append("pipeline 不合法")
    seq = book["seq"]
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        problems.append("seq 必須是正整數")
    as_of, until = _time(book["as_of_bar"]), _time(book["valid_until"])
    if as_of is None or until is None:
        problems.append("as_of_bar / valid_until 必須是 UTC ISO 時刻（+00:00）")
    elif until <= as_of:
        problems.append("valid_until 必須晚於 as_of_bar")
    if _time(book["recorded_at"]) is None:
        problems.append("recorded_at 必須是 UTC ISO 時刻")
    if not isinstance(book["decision_timeframe"], str) or not TIMEFRAME.fullmatch(book["decision_timeframe"]):
        problems.append("decision_timeframe 不合法")
    status = book["status"]
    if status == "ok":
        if book["invalid_reason"] is not None:
            problems.append("status=ok 時 invalid_reason 必須為 null")
        if not isinstance(book["positions"], list) or not isinstance(book["pending"], list):
            problems.append("status=ok 時 positions、pending 必須是列表")
        else:
            for i, leg in enumerate(book["positions"]):
                _check_position(leg, f"positions[{i}]", problems, engine)
            for i, leg in enumerate(book["pending"]):
                _check_pending(leg, f"pending[{i}]", problems, engine)
            ids = [leg.get("leg_id") for leg in (*book["positions"], *book["pending"])
                   if isinstance(leg, dict) and isinstance(leg.get("leg_id"), str)]   # 非字串的已在上面記為不合法
            if len(ids) != len(set(ids)):
                problems.append("leg_id 在同一份目標內必須唯一")
    elif status == "invalid":
        if not isinstance(book["invalid_reason"], str) or not book["invalid_reason"].strip():
            problems.append("status=invalid 必須附 invalid_reason")
        if book["positions"] is not None or book["pending"] is not None:
            problems.append("status=invalid 時 positions、pending 必須為 null（不可被讀成「全平」）")
    else:
        problems.append("status 只能是 ok/invalid")
    rb = book["risk_basis"]
    if _keys(rb, RISK_KEYS, "risk_basis", problems):
        if _keys(rb["sizing"], SIZING_KEYS, "risk_basis.sizing", problems):
            s = rb["sizing"]
            if s["mode"] not in ("fixed", "risk"):
                problems.append("risk_basis.sizing.mode 只能是 fixed/risk")
            for k in ("lots", "risk_pct"):
                if s[k] is not None and not _pos_num(s[k]):
                    problems.append(f"risk_basis.sizing.{k} 必須是正數或 null")
        for k in ("pip_size", "contract_size", "lot_step", "min_lot"):
            if not _pos_num(rb[k]):
                problems.append(f"risk_basis.{k} 必須是正數")
        if rb["initial_balance"] is not None and not _pos_num(rb["initial_balance"]):
            problems.append("risk_basis.initial_balance 必須是正數或 null")
    sh = book["shadow"]
    if engine == "native" or sh is not None:
        if _keys(sh, SHADOW_KEYS, "shadow", problems):
            for k in ("balance", "equity"):
                if not _num(sh[k]):
                    problems.append(f"shadow.{k} 必須是有限數")
            for k in ("n_closed", "n_decisions"):
                if isinstance(sh[k], bool) or not isinstance(sh[k], int) or sh[k] < 0:
                    problems.append(f"shadow.{k} 必須是非負整數")
            if sh["as_of"] is not None and _time(sh["as_of"]) is None:
                problems.append("shadow.as_of 必須是 UTC ISO 時刻或 null")
    if not problems:
        try:
            expected = intent_sha256(book)
        except ValueError as exc:                     # NaN/Inf 混進來
            problems.append(f"無法規範編碼：{exc}")
        else:
            if book["intent_sha256"] != expected:
                problems.append("intent_sha256 與內容不符")
    if not problems:
        try:
            _canonical(book)
        except ValueError as exc:
            problems.append(f"無法規範編碼：{exc}")
    if problems:
        raise TargetBookError(problems)


# ── 我方引擎的推導 ─────────────────────────────────────
class _Unmappable(Exception):
    pass


def _f(v):
    return None if v is None else float(v)


def _position_leg(pos, symbol, pip):
    d = 1 if pos["direction"] == "long" else -1
    lots, entry = float(pos["lots"]), float(pos["entry_price"])
    entry_lots = float(pos.get("entry_lots", lots))
    return {
        "leg_id": f"t{int(pos['trade_id'])}", "symbol": symbol, "side": pos["direction"], "state": "open",
        "lots": lots, "stop": float(pos["stop"]), "target": _f(pos["target"]),
        "entry_time": iso_utc(pos["entry_time"]), "entry_price": entry,
        "risk_basis": {
            "size_factor": float(pos.get("size_factor", 1.0)), "entry_lots": entry_lots,
            "remaining_fraction": round(lots / entry_lots, 10),
            "entry_stop_distance_pips": round(abs(entry - float(pos["initial_stop"])) / pip, 6) or None,
            "stop_distance_pips": round((entry - float(pos["stop"])) * d / pip, 6),
        },
    }


def _order_leg(o, leg_id, symbol, pip, *, order_ref, bars_left):
    expire_at = o.get("expire_at")
    return {
        "leg_id": leg_id, "symbol": symbol, "side": o["direction"], "type": o["kind"],
        "price": float(o["price"]), "lots": None, "stop": float(o["stop"]), "target": _f(o.get("target")),
        "expiry": {"expire_at": None if expire_at is None else iso_utc(expire_at), "bars_left": bars_left},
        "order_ref": order_ref,
        "risk_basis": {"size_factor": float(o.get("size_factor", 1.0)),
                       "stop_distance_pips": round(abs(float(o["price"]) - float(o["stop"])) / pip, 6) or None},
    }


def _apply_native(snap, symbol, spec, as_of_bar):
    pip = float(spec["pip_size"])
    pos, order, pend = snap.get("position"), snap.get("order"), snap.get("pending")
    n_closed = snap.get("n_closed")
    if isinstance(n_closed, bool) or not isinstance(n_closed, int) or n_closed < 0:
        raise _Unmappable("快照缺 n_closed，無法給未成交入場編 leg_id")
    if pos is not None and order is not None:
        raise _Unmappable("持倉與生效中的掛單並存，與本引擎語義（掛單只在空倉時生效）不符")
    next_leg = f"t{n_closed + 1}"
    positions = [] if pos is None else [_position_leg(pos, symbol, pip)]
    if pos is not None and int(pos["trade_id"]) != n_closed + 1:
        raise _Unmappable(f"持倉 trade_id={pos['trade_id']} 與已平倉筆數 {n_closed} 不銜接")
    pending = [] if order is None else [
        _order_leg(order, next_leg, symbol, pip, order_ref=int(order["order_id"]), bars_left=order.get("bars_left"))]
    if pend is None:
        return positions, pending
    if iso_utc(pend["signal_time"]) != as_of_bar:
        raise _Unmappable(f"待成交指令的信號時刻 {pend['signal_time']} 不是最近判定根 {as_of_bar}")
    kind = pend.get("kind")
    if kind in ORDER_TYPES and "price" in pend and "direction" in pend:      # PlaceOrder（kind 被指令自身的 stop/limit 覆蓋）
        if pos is not None:
            raise _Unmappable("已有持倉時不可能有待生效的掛單指令")
        return positions, [_order_leg(pend, next_leg, symbol, pip, order_ref=None, bars_left=pend.get("expire_bars"))]
    if kind == "open":
        if pos is not None:
            raise _Unmappable("已有持倉時不可能有待成交的開倉指令")
        leg = {"leg_id": next_leg, "symbol": symbol, "side": pend["direction"], "state": "entering", "lots": None,
               "stop": float(pend["stop"]), "target": _f(pend.get("target")), "entry_time": None,
               "entry_price": None,
               "risk_basis": {"size_factor": float(pend.get("size_factor", 1.0)), "entry_lots": None,
                              "remaining_fraction": 1.0, "entry_stop_distance_pips": None,
                              "stop_distance_pips": None}}
        return [leg], []                                   # 市價開倉替換生效中的掛單
    if kind == "cancel":
        if order is None:
            raise _Unmappable("待成交的撤單指令卻沒有生效中的掛單")
        return positions, []
    if kind in ("modify", "close"):
        if pos is None:
            raise _Unmappable(f"待成交的 {kind} 指令卻沒有持倉")
        leg = positions[0]
        if kind == "modify":
            if pend.get("stop") is not None:
                leg["stop"] = float(pend["stop"])
            if pend.get("target") is not None:
                leg["target"] = float(pend["target"])
            if pend.get("clear_target", False) is True:
                leg["target"] = None
            d = 1 if leg["side"] == "long" else -1
            leg["risk_basis"]["stop_distance_pips"] = round((leg["entry_price"] - leg["stop"]) * d / pip, 6)
            return positions, pending
        frac = float(pend.get("fraction", 1.0))
        if not 0 < frac <= 1:
            raise _Unmappable(f"平倉比例 {frac} 不在 (0, 1]")
        if frac == 1.0:
            return [], pending
        step, mn = float(spec["lot_step"]), float(spec["min_lot"])
        part = floor_lots(leg["lots"] * frac, step)
        if part < mn - 1e-12:                              # 引擎會拒：部位不變
            return positions, pending
        rest = round(leg["lots"] - part, 10)
        if rest < mn - 1e-12:                              # 剩餘不足最小手：整筆全平
            return [], pending
        leg["lots"] = rest
        leg["risk_basis"]["remaining_fraction"] = round(rest / leg["risk_basis"]["entry_lots"], 10)
        return positions, pending
    raise _Unmappable(f"未知的待成交指令種類 {kind!r}")


def derive_native(snapshot: dict, config: dict, *, seq: int, as_of_bar, valid_until, recorded_at,
                  shadow_as_of=None) -> dict:
    """由影子執行快照 + 管道設定推導一份目標持倉單（已校驗）。

    snapshot：``ForwardExecution.snapshot()`` 或其 JSON 形式（遠端工作站回傳、賬本 status["execution"]）。
    config：影子管道設定（journal 裡的 config：id、strategy、version、symbol、timeframe、spec、sizing、
      initial_balance、deps_sha256、code_sha256、sheet_sha256）。
    """
    snap = json.loads(json.dumps(_jsonable(snapshot), allow_nan=False))
    spec, sizing = config["spec"], config["sizing"]
    as_of_bar, valid_until = iso_utc(as_of_bar), iso_utc(valid_until)
    try:
        positions, pending = _apply_native(snap, config["symbol"], spec, as_of_bar)
        status, reason = "ok", None
    except _Unmappable as exc:
        positions, pending, status, reason = None, None, "invalid", str(exc)
    except (KeyError, TypeError, ValueError) as exc:
        positions, pending, status, reason = None, None, "invalid", f"快照欄位異常：{type(exc).__name__}: {exc}"
    book = {
        "schema": SCHEMA, "schema_version": SCHEMA_VERSION,
        "strategy_id": f"{config['strategy']}:v{int(config['version'])}",
        "engine": "native", "engine_version": config["deps_sha256"],
        "strategy_fingerprint": {"code_sha256": config["code_sha256"], "sheet_sha256": config["sheet_sha256"]},
        "pipeline": config["id"], "seq": seq, "as_of_bar": as_of_bar, "valid_until": valid_until,
        "decision_timeframe": config["timeframe"], "status": status, "invalid_reason": reason,
        "positions": positions, "pending": pending,
        "risk_basis": {
            "sizing": {"mode": sizing["mode"],
                       "lots": float(sizing["lots"]) if sizing["mode"] == "fixed" else None,
                       "risk_pct": float(sizing["risk_pct"]) if sizing["mode"] == "risk" else None},
            "initial_balance": _f(config.get("initial_balance")),
            "pip_size": float(spec["pip_size"]), "contract_size": float(spec["contract_size"]),
            "lot_step": float(spec["lot_step"]), "min_lot": float(spec["min_lot"])},
        "shadow": {"balance": float(snap["balance"]), "equity": float(snap.get("equity", snap["balance"])),
                   "n_closed": int(snap.get("n_closed", 0)), "n_decisions": int(snap.get("n_decisions", 0)),
                   "as_of": None if shadow_as_of is None else iso_utc(shadow_as_of)},
        "recorded_at": iso_utc(recorded_at),
    }
    book["intent_sha256"] = intent_sha256(book)
    validate(book)
    return book
