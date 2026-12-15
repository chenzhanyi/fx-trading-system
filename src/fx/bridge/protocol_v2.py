"""橋接協議 v2（下單）：唯一定義與嚴格校驗器。

下單 EA（mt4/FxOrderEA.mq4）照 docs/橋接協議.md 的「v2」一節實現；那一節的字段表與這裡的 SCHEMA、
RESPONSE_SCHEMA 一一對應，tests/test_live_protocol_v2.py 把文檔、EA 源碼裡出現的字段名與這裡核對。

MT4 的 WebRequest 只能往外連，所以 EA **輪詢**：
- ``POST /bridge/v2/book``：全部票據（含掛單）、最近平倉歷史、帳戶淨值保證金、品種交易限制、EA 已執行指令清單；
  定時推送，每次執行指令後也推一次。
- ``POST /bridge/v2/commands``：取待辦指令（回應裡的 ``commands``）。
- ``POST /bridge/v2/results``：回報執行結果；回應的 ``acked`` 列出網關已記下的 cid，EA 才把它出隊。

傳輸與 v1 相同：UTF-8 JSON、``X-FX-Bridge-Token`` 令牌頭、不許重複字段與 NaN。v1 的三個路徑與校驗不受影響。
"""
from __future__ import annotations

import re

from .protocol import (MAX_SYMBOLS, SYM_RE, T_MAX, T_MIN, TOKEN_HEADER, ProtocolError,  # noqa: F401
                       _check_digits_point, parse_json)

PROTO_VERSION = 2
PATHS = {"/bridge/v2/commands": "commands", "/bridge/v2/results": "results", "/bridge/v2/book": "book"}

# MT4 OP_* 原值
ORDER_TYPES = {0: "buy", 1: "sell", 2: "buylimit", 3: "selllimit", 4: "buystop", 5: "sellstop"}
OPS = ("open", "pending", "modify", "close", "delete")
RESULT_STATUS = ("done", "rejected", "expired")
TRADE_MODES = ("demo", "real", "contest")
BOOK_REASONS = ("init", "periodic", "action", "reconnect")
CID_RE = re.compile(r"[0-9a-f]{16}")
BOOT_RE = re.compile(r"[A-Za-z0-9]{8,32}")
COMMENT_RE = re.compile(r"[A-Za-z0-9:|_.#\-]{1,31}")      # 網關發出的訂單註釋（MT4 上限 31 字）
MAX_RESULTS = 50
MAX_ORDERS = 500
MAX_CLOSED = 200
MAX_DONE = 500
MAX_COMMANDS = 10
MAGIC_MAX = 2 ** 31 - 1

ENVELOPE = {
    "proto": ("int", True, "協議版本，固定 2"),
    "ea": ("str", True, "下單 EA 版本號"),
    "source": ("obj:source", True, "券商服務器與公司（同 v1）"),
    "times": ("obj:times", True, "發包時刻的三個時間（同 v1）"),
    "account": ("obj:account", True, "帳戶身份：網關憑它做帳戶白名單"),
    "boot": ("str", True, "EA 本次加載的隨機標識（8–32 個英數字）；變了 = EA 重啟，網關重新對賬"),
}
SCHEMA = {
    "source": {
        "server": ("str", True, "AccountServer()：券商服務器名"),
        "company": ("str", True, "AccountCompany()：券商公司名"),
        "instance": ("str", False, "可選的終端標識"),
    },
    "times": {
        "server": ("int", True, "TimeCurrent()：券商服務器時間"),
        "gmt": ("int", True, "TimeGMT()：EA 電腦按自己時鐘算的 GMT；網關據此換算指令期限"),
        "local": ("int", True, "TimeLocal()：EA 電腦本地時間"),
    },
    "account": {
        "login": ("int", True, "AccountNumber()：帳號"),
        "trade_mode": ("str", True, "IsDemo() ⟹ demo，否則 real（contest 保留）"),
        "currency": ("str", True, "AccountCurrency()"),
    },
    "commands": {
        **ENVELOPE,
        "max": ("int", True, "這次最多要幾條指令（1–10）"),
    },
    "results": {
        **ENVELOPE,
        "results": ("list:result", True, "執行結果（1–50 條）；未被 acked 的下次重發"),
    },
    "result": {
        "cid": ("str", True, "指令的 client_id（16 位十六進制）"),
        "op": ("str", True, "open / pending / modify / close / delete"),
        "status": ("str", True, "done（成功）/ rejected（券商或 EA 拒絕）/ expired（過了 not_after 未執行）"),
        "err": ("int", True, "GetLastError() 原值；EA 自身檢查拒絕用負數（見錯誤碼表）；成功為 0"),
        "msg": ("str", True, "給人看的原因（可空）"),
        "ticket": ("int", True, "操作的票據；open/pending 成功時是新票據；失敗為 0"),
        "rest_ticket": ("int", True, "部分平倉後剩餘部位的新票據（MT4 會換票）；沒有為 0"),
        "price": ("float", True, "成交／平倉／掛單價；沒有為 0"),
        "lots": ("float", True, "成交或平掉的手數；沒有為 0"),
        "at": ("int", True, "執行完成時的 TimeCurrent()"),
    },
    "book": {
        **ENVELOPE,
        "reason": ("str", True, "init / periodic / action / reconnect"),
        "terminal": ("obj:terminal", True, "終端與 EA 狀態"),
        "funds": ("obj:funds", True, "帳戶資金"),
        "symbols": ("list:sym_info", True, "EA 管理的品種與券商交易限制"),
        "orders": ("list:order", True, "全部未平倉票據與掛單（不論 magic）"),
        "closed": ("list:closed", True, "最近的歷史票據（magic 非 0，最多 200 張，含被刪掉的掛單）"),
        "done": ("list:done", True, "EA 已處理過的 cid（最近 500 條，持久化在 MQL4/Files）"),
    },
    "terminal": {
        "connected": ("bool", True, "IsConnected()"),
        "trade_allowed": ("bool", True, "IsTradeAllowed()：自動交易按鈕與 EA 允許實時交易"),
        "guard_ok": ("bool", True, "EA 自身的帳戶守衛：IsDemo() 且帳號、服務器與輸入參數一致"),
    },
    "funds": {
        "balance": ("float", True, "AccountBalance()"),
        "equity": ("float", True, "AccountEquity()"),
        "margin": ("float", True, "AccountMargin()"),
        "free_margin": ("float", True, "AccountFreeMargin()"),
        "leverage": ("int", True, "AccountLeverage()"),
    },
    "sym_info": {
        "sym": ("str", True, "券商品種名"),
        "digits": ("int", True, "MODE_DIGITS"),
        "point": ("float", True, "MODE_POINT"),
        "bid": ("float", True, "MODE_BID"),
        "ask": ("float", True, "MODE_ASK"),
        "stop_level": ("int", True, "MODE_STOPLEVEL：止損止盈與現價的最小距離（point）"),
        "freeze_level": ("int", True, "MODE_FREEZELEVEL：凍結區間（point）"),
        "lot_step": ("float", True, "MODE_LOTSTEP"),
        "lot_min": ("float", True, "MODE_MINLOT"),
        "lot_max": ("float", True, "MODE_MAXLOT"),
        "trade_allowed": ("bool", True, "MODE_TRADEALLOWED"),
        "lot_size": ("float", False, "MODE_LOTSIZE：一手的合約大小（網關與 config/symbols.yaml 核對；舊 EA 沒有 ⟹ 當缺失）"),
        "tick_size": ("float", False, "MODE_TICKSIZE：最小價格變動"),
        "tick_value": ("float", False, "MODE_TICKVALUE：一手每 tick_size 價格變動的帳戶幣價值"),
    },
    "order": {
        "ticket": ("int", True, "OrderTicket()"),
        "sym": ("str", True, "OrderSymbol()"),
        "type": ("int", True, "OrderType()：0 buy、1 sell、2 buylimit、3 selllimit、4 buystop、5 sellstop"),
        "lots": ("float", True, "OrderLots()"),
        "open_price": ("float", True, "OrderOpenPrice()"),
        "sl": ("float", True, "OrderStopLoss()（0 = 沒有）"),
        "tp": ("float", True, "OrderTakeProfit()（0 = 沒有）"),
        "magic": ("int", True, "OrderMagicNumber()"),
        "comment": ("str", True, "OrderComment()（券商可能改寫，例如部分平倉後的 from #…）"),
        "open_time": ("int", True, "OrderOpenTime()（服務器時間）"),
    },
    "closed": {
        "ticket": ("int", True, "OrderTicket()"),
        "sym": ("str", True, "OrderSymbol()"),
        "type": ("int", True, "OrderType()"),
        "lots": ("float", True, "OrderLots()"),
        "open_price": ("float", True, "OrderOpenPrice()"),
        "close_price": ("float", True, "OrderClosePrice()"),
        "close_time": ("int", True, "OrderCloseTime()（服務器時間）"),
        "magic": ("int", True, "OrderMagicNumber()"),
        "comment": ("str", True, "OrderComment()（券商可能附 [sl]、[tp]）"),
        "profit": ("float", False, "OrderProfit()：券商算的盈虧（帳戶幣，不含隔夜與佣金）"),
        "swap": ("float", False, "OrderSwap()：隔夜利息（帳戶幣）"),
        "commission": ("float", False, "OrderCommission()：佣金（帳戶幣，通常為負）"),
    },
    "done": {
        "cid": ("str", True, "已處理的 client_id"),
        "status": ("str", True, "done / rejected / expired"),
        "err": ("int", True, "當時的錯誤碼"),
        "ticket": ("int", True, "當時的票據（沒有為 0）"),
    },
}
# 網關 → EA 的回應（EA 只讀這些字段；其餘只供人看）
RESPONSE_SCHEMA = {
    "commands_reply": {
        "ok": ("bool", True, "true"),
        "commands": ("list:command", True, "待執行指令（0 至 max 條，按順序逐條執行）"),
    },
    "command": {
        "cid": ("str", True, "client_id（16 位十六進制）；EA 已處理過的 cid 直接回報上次結果"),
        "op": ("str", True, "open / pending / modify / close / delete"),
        "sym": ("str", True, "券商品種名"),
        "type": ("int", True, "open/pending 的 MT4 訂單類型；其他為 -1"),
        "lots": ("float", True, "open/pending 的手數、close 要平掉的手數；其他為 0"),
        "price": ("float", True, "pending 掛單價、modify 掛單的新價；市價單與其他為 0"),
        "sl": ("float", True, "止損價（open/pending/modify）"),
        "tp": ("float", True, "止盈價（0 = 沒有）"),
        "magic": ("int", True, "策略的 magic 號"),
        "comment": ("str", True, "訂單註釋（fx2:<cid>:<leg8>，≤ 31 字）"),
        "ticket": ("int", True, "modify/close/delete 的票據；其他為 0"),
        "not_after": ("int", True, "EA 時鐘（TimeGMT()）上的期限：過了就不執行，回報 expired"),
        "acct": ("int", False, "（2.04）預期的帳號；與 EA 當下登入的帳號不同 ⟹ 拒絕（-8 帳戶已切換）"),
    },
    "results_reply": {
        "ok": ("bool", True, "true"),
        "acked": ("list:str", True, "已記下的 cid；EA 把它們出隊"),
    },
}
RESPONSE_KEYS_READ_BY_EA = set(RESPONSE_SCHEMA["command"]) | {"commands", "acked"}


def request_keys() -> set[str]:
    out = set()
    for spec in SCHEMA.values():
        out.update(spec)
    return out


# ── 結構 ─────────────────────────────────────────────────
def _check_type(v, typ: str, where: str):
    if typ == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            raise ProtocolError(f"{where} 應是整數")
    elif typ == "float":
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
            raise ProtocolError(f"{where} 應是數字")
    elif typ == "bool":
        if not isinstance(v, bool):
            raise ProtocolError(f"{where} 應是 true / false")
    elif typ == "str":
        if not isinstance(v, str):
            raise ProtocolError(f"{where} 應是字符串")
        if len(v) > 128:
            raise ProtocolError(f"{where} 太長（> 128 字）")
        if any(ord(ch) < 32 for ch in v):
            raise ProtocolError(f"{where} 有控制字符")
    elif typ.startswith("obj:"):
        if not isinstance(v, dict):
            raise ProtocolError(f"{where} 應是對象")
        _check_obj(v, typ[4:], where)
    elif typ.startswith("list:"):
        if not isinstance(v, list):
            raise ProtocolError(f"{where} 應是數組")
        inner = typ[5:]
        for i, x in enumerate(v):
            if inner == "str":
                _check_type(x, "str", f"{where}[{i}]")
            else:
                if not isinstance(x, dict):
                    raise ProtocolError(f"{where}[{i}] 應是對象")
                _check_obj(x, inner, f"{where}[{i}]")
    else:                                   # pragma: no cover
        raise AssertionError(typ)


def _spec(name):
    return SCHEMA.get(name) or RESPONSE_SCHEMA[name]


def _check_obj(obj: dict, name: str, where: str):
    spec = _spec(name)
    extra = sorted(set(obj) - set(spec))
    if extra:
        raise ProtocolError(f"{where or '包'}有協議裡沒有的字段：{', '.join(extra)}")
    for k, (typ, req, _) in spec.items():
        if k not in obj:
            if req:
                raise ProtocolError(f"{where + '.' if where else ''}{k} 缺失")
            continue
        _check_type(obj[k], typ, f"{where + '.' if where else ''}{k}")


# ── 值域 ─────────────────────────────────────────────────
def _time(v, where, allow_zero=False):
    if allow_zero and v == 0:
        return
    if not T_MIN <= v < T_MAX:
        raise ProtocolError(f"{where} 時間超出合理範圍（{v}）")


def _sym(s, where):
    if not SYM_RE.fullmatch(s):
        raise ProtocolError(f"{where} 品種名不合法：{s!r}")


def _nonneg(v, where):
    if v < 0:
        raise ProtocolError(f"{where} 不能為負")


def _cid(v, where):
    if not CID_RE.fullmatch(v):
        raise ProtocolError(f"{where} 不是 16 位十六進制 cid")


def _envelope(obj):
    if obj["proto"] != PROTO_VERSION:
        raise ProtocolError(f"協議版本 {obj['proto']} 不支持（這個路徑只收 {PROTO_VERSION}）")
    if not obj["ea"] or len(obj["ea"]) > 32:
        raise ProtocolError("ea 版本號為空或太長")
    if not obj["source"]["server"].strip():
        raise ProtocolError("source.server 為空")
    inst = obj["source"].get("instance")
    if inst is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", inst, flags=re.ASCII):
        raise ProtocolError("source.instance 不合法")
    for k in ("server", "gmt", "local"):
        _time(obj["times"][k], f"times.{k}")
    acc = obj["account"]
    if not 0 < acc["login"] < 2 ** 63:
        raise ProtocolError("account.login 必須是正整數")
    if acc["trade_mode"] not in TRADE_MODES:
        raise ProtocolError("account.trade_mode 只能是 demo / real / contest")
    if not re.fullmatch(r"[A-Z]{3,4}", acc["currency"]):
        raise ProtocolError("account.currency 不合法")
    if not BOOT_RE.fullmatch(obj["boot"]):
        raise ProtocolError("boot 須為 8–32 個英數字")


def _check_result(r, w):
    _cid(r["cid"], f"{w}.cid")
    if r["op"] not in OPS:
        raise ProtocolError(f"{w}.op 不合法")
    if r["status"] not in RESULT_STATUS:
        raise ProtocolError(f"{w}.status 不合法")
    for k in ("ticket", "rest_ticket", "price", "lots"):
        _nonneg(r[k], f"{w}.{k}")
    _time(r["at"], f"{w}.at")
    if r["status"] == "done" and r["err"] != 0:
        raise ProtocolError(f"{w} 成功時 err 必須為 0")


def _check_order_like(o, w, closed=False):
    if o["ticket"] <= 0:
        raise ProtocolError(f"{w}.ticket 必須為正")
    _sym(o["sym"], f"{w}.sym")
    if o["type"] not in ORDER_TYPES:
        raise ProtocolError(f"{w}.type 只能是 0–5")
    if not o["lots"] > 0:
        raise ProtocolError(f"{w}.lots 必須為正")
    if not 0 <= o["magic"] <= MAGIC_MAX:
        raise ProtocolError(f"{w}.magic 超出範圍")
    for k in (("open_price", "close_price") if closed else ("open_price", "sl", "tp")):
        _nonneg(o[k], f"{w}.{k}")
    _time(o["close_time"] if closed else o["open_time"], f"{w}.{'close_time' if closed else 'open_time'}")


def validate(kind: str, obj: dict) -> dict:
    """校驗 EA 發來的一個包；不合格拋 ProtocolError（整包拒收）。"""
    if kind not in ("commands", "results", "book"):
        raise ProtocolError("未知的包類型", 404)
    _check_obj(obj, kind, "")
    _envelope(obj)
    if kind == "commands":
        if not 1 <= obj["max"] <= MAX_COMMANDS:
            raise ProtocolError(f"max 應在 1–{MAX_COMMANDS}")
    elif kind == "results":
        if not 1 <= len(obj["results"]) <= MAX_RESULTS:
            raise ProtocolError(f"results 應有 1–{MAX_RESULTS} 條")
        for i, r in enumerate(obj["results"]):
            _check_result(r, f"results[{i}]")
    else:
        if obj["reason"] not in BOOK_REASONS:
            raise ProtocolError("reason 不合法")
        f = obj["funds"]
        if not 0 <= f["leverage"] <= 100000:
            raise ProtocolError("funds.leverage 超出範圍")
        if len(obj["symbols"]) > MAX_SYMBOLS:
            raise ProtocolError(f"symbols 最多 {MAX_SYMBOLS} 個")
        seen = set()
        for i, s in enumerate(obj["symbols"]):
            w = f"symbols[{i}]"
            _sym(s["sym"], f"{w}.sym")
            if s["sym"] in seen:
                raise ProtocolError(f"symbols 裡 {s['sym']} 重複")
            seen.add(s["sym"])
            _check_digits_point(s["digits"], s["point"], w)
            for k in ("bid", "ask"):
                _nonneg(s[k], f"{w}.{k}")
            if s["stop_level"] < 0 or s["freeze_level"] < 0:
                raise ProtocolError(f"{w} stop_level / freeze_level 不能為負")
            if not (s["lot_step"] > 0 and s["lot_min"] > 0 and s["lot_max"] >= s["lot_min"]):
                raise ProtocolError(f"{w} 手數限制不自洽")
            for k in ("lot_size", "tick_size", "tick_value"):      # 可選（舊 EA 沒有）；0 = 終端沒給，網關當缺失
                if k in s:
                    _nonneg(s[k], f"{w}.{k}")
        for key, cap in (("orders", MAX_ORDERS), ("closed", MAX_CLOSED), ("done", MAX_DONE)):
            if len(obj[key]) > cap:
                raise ProtocolError(f"{key} 最多 {cap} 條")
        tickets = set()
        for i, o in enumerate(obj["orders"]):
            _check_order_like(o, f"orders[{i}]")
            if o["ticket"] in tickets:
                raise ProtocolError(f"orders 裡票據 {o['ticket']} 重複")
            tickets.add(o["ticket"])
        for i, o in enumerate(obj["closed"]):
            _check_order_like(o, f"closed[{i}]", closed=True)
        for i, d in enumerate(obj["done"]):
            _cid(d["cid"], f"done[{i}].cid")
            if d["status"] not in RESULT_STATUS:
                raise ProtocolError(f"done[{i}].status 不合法")
            _nonneg(d["ticket"], f"done[{i}].ticket")
    return obj


def validate_command(c: dict) -> dict:
    """網關發出前自檢一條指令（防止把壞指令交給 EA）。"""
    _check_obj(c, "command", "command")
    _cid(c["cid"], "command.cid")
    if c["op"] not in OPS:
        raise ProtocolError("command.op 不合法")
    _sym(c["sym"], "command.sym")
    if c["op"] == "open" and c["type"] not in (0, 1):
        raise ProtocolError("open 的 type 只能是 0/1")
    if c["op"] == "pending" and c["type"] not in (2, 3, 4, 5):
        raise ProtocolError("pending 的 type 只能是 2–5")
    if c["op"] in ("modify", "close", "delete") and (c["type"] != -1 or c["ticket"] <= 0):
        raise ProtocolError(f"{c['op']} 必須帶票據、type=-1")
    if c["op"] in ("open", "pending", "close") and not c["lots"] > 0:
        raise ProtocolError(f"{c['op']} 的 lots 必須為正")
    if c["op"] in ("open", "pending") and c["ticket"] != 0:
        raise ProtocolError("open/pending 不許帶票據")
    if c["op"] == "pending" and not c["price"] > 0:
        raise ProtocolError("pending 必須有掛單價")
    for k in ("lots", "price", "sl", "tp"):
        _nonneg(c[k], f"command.{k}")
    if c["op"] in ("open", "pending") and not c["sl"] > 0:
        raise ProtocolError("開倉與掛單必須帶止損")
    if not 0 < c["magic"] <= MAGIC_MAX:
        raise ProtocolError("command.magic 超出範圍")
    if not COMMENT_RE.fullmatch(c["comment"]):
        raise ProtocolError("command.comment 不合法")
    _time(c["not_after"], "command.not_after")
    return c
