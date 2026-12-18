"""橋接協議 v1 的唯一定義與嚴格校驗器。

EA（mt4/FxBridgeEA.mq4）照 docs/橋接協議.md 實現；那份文檔與這裡的 SCHEMA 一一對應，
tests/test_bridge_protocol.py 會把文檔、EA 源碼裡出現的字段名與這裡核對。

傳輸：EA 用 MT4 內置 WebRequest 發 HTTP POST，請求體是 UTF-8 JSON，
請求頭 Content-Type: application/json，X-FX-Bridge-Token: <共享令牌>。

約定
- 所有時間都是整數秒（MT4 的 datetime，1970-01-01 起）。`times.server` 和 K 線的 `t` 是券商服務器時間，
  `times.gmt` 是 EA 所在電腦按自己的時鐘與時區算出的 GMT，`times.local` 是那台電腦的本地時間。
- K 線一律是 **買價（bid）** 線：MT4 的 K 線本身就是買價。賣價由接收端按「買價 + 點差 × point」得到。
- 點差單位是券商的 point（MarketInfo(sym, MODE_SPREAD) 的原值，整數）；avg 是採樣平均，可帶小數。
- `t` 是 K 線開盤時刻（服務器時間），必須是 60 的整數倍，同一包裡嚴格遞增。
- 實時根（bf=0）必須帶 `off`（這根收盤時 TimeCurrent()−TimeGMT() 的原值）和 `sp`（分鐘內點差採樣）；
  補發根（bf=1）兩者都不許帶（歷史根沒有分鐘內點差，時差由接收端判定）。
"""
from __future__ import annotations

import json
import math
import re

PROTO_VERSION = 1
PATHS = {"/bridge/v1/hello": "hello", "/bridge/v1/bars": "bars", "/bridge/v1/heartbeat": "heartbeat"}
TOKEN_HEADER = "X-FX-Bridge-Token"

# 時間合理範圍（MT4 datetime 秒）：2000-01-01 至 2100-01-01
T_MIN, T_MAX = 946684800, 4102444800
SYM_RE = re.compile(r"[A-Za-z0-9._#+\-]{1,32}")
MAX_SYMBOLS = 32
MAX_SPREAD_PTS = 1_000_000
MAX_TICKS = 10_000_000
MAX_OFFSET_S = 16 * 3600          # 時差原值的絕對值上限（含週末 TimeCurrent 停住造成的偏差另由接收端判）

# ── 字段表（唯一定義）──────────────────────────────────────
# 每個字段：(類型, 是否必填, 說明)。類型：int / float / bool / str / obj:<名> / list:<名>
ENVELOPE = {
    "proto": ("int", True, "協議版本，固定 1"),
    "ea": ("str", True, "EA 版本號，例如 1.0"),
    "source": ("obj:source", True, "數據來源（券商）"),
    "times": ("obj:times", True, "發包時刻的三個時間"),
}
SCHEMA = {
    "source": {
        "server": ("str", True, "AccountServer()：券商服務器名，用來區分數據來源"),
        "company": ("str", True, "AccountCompany()：券商公司名"),
        "instance": ("str", False, "可選的發送端實例標識；同一券商服務器的不同終端可分開落盤"),
    },
    "times": {
        "server": ("int", True, "TimeCurrent()：券商服務器時間（最近一筆報價的時刻）"),
        "gmt": ("int", True, "TimeGMT()：EA 電腦按自己時鐘算的 GMT"),
        "local": ("int", True, "TimeLocal()：EA 電腦的本地時間"),
    },
    "hello": {
        **ENVELOPE,
        "symbols": ("list:hello_sym", True, "要推送的品種（1–32 個）"),
        "backfill_days": ("int", True, "EA 的回補上限天數（0–60）"),
    },
    "hello_sym": {
        "sym": ("str", True, "券商品種名，例如 EURUSD 或 EURUSD.m"),
        "digits": ("int", True, "MarketInfo(sym, MODE_DIGITS)"),
        "point": ("float", True, "MarketInfo(sym, MODE_POINT)"),
    },
    "bars": {
        **ENVELOPE,
        "sym": ("str", True, "券商品種名"),
        "digits": ("int", True, "MarketInfo(sym, MODE_DIGITS)"),
        "point": ("float", True, "MarketInfo(sym, MODE_POINT)"),
        "spread_now": ("int", True, "發包時的點差（point），供即時狀態與協議相容；不參與補發根賣價估計"),
        "range": ("obj:range", True, "這一包覆蓋的服務器時間範圍：EA 保證把歷史裡這段的每一根都發了"),
        "bars": ("list:bar", True, "K 線（1 至上限根，t 嚴格遞增）"),
    },
    "range": {
        "from": ("int", True, "起（含），服務器時間"),
        "to": ("int", True, "止（含），服務器時間；= 最後一根的 t"),
    },
    "bar": {
        "t": ("int", True, "開盤時刻，服務器時間，60 的倍數"),
        "o": ("float", True, "買價開"),
        "h": ("float", True, "買價高"),
        "l": ("float", True, "買價低"),
        "c": ("float", True, "買價收"),
        "v": ("int", True, "tick 數（iVolume）"),
        "bf": ("int", True, "0 = 實時根，1 = 補發根"),
        "off": ("int", False, "實時根必填：這根收盤時 TimeCurrent()−TimeGMT()（秒，原值）"),
        "sp": ("obj:spread", False, "實時根必填：分鐘內點差採樣"),
    },
    "spread": {
        "c": ("int", True, "收盤時點差（最後一次採樣）"),
        "max": ("int", True, "最大"),
        "avg": ("float", True, "平均"),
        "n": ("int", True, "採樣次數（≥1）"),
    },
    "heartbeat": {
        **ENVELOPE,
        "connected": ("bool", True, "IsConnected()：終端是否連著券商行情"),
        "queue": ("int", True, "還沒發出去的實時點差記錄條數"),
        "dropped": ("int", True, "隊列溢出累計丟掉的條數（這些根會改由補發補上）"),
        "symbols": ("list:hb_sym", True, "各品種當前報價"),
    },
    "hb_sym": {
        "sym": ("str", True, "券商品種名"),
        "tick": ("int", True, "MarketInfo(sym, MODE_TIME)：最近一筆報價的服務器時間"),
        "bid": ("float", True, "當前買價"),
        "spread": ("int", True, "當前點差（point）"),
    },
}
# 回應裡 EA 會讀的字段（其餘字段只供人看日誌）
RESPONSE_KEYS_READ_BY_EA = {"need", "wanted_symbols", "symbols_rev"}


def request_keys() -> set[str]:
    """請求裡所有可能出現的字段名（供 EA 源碼字段一致性檢查）。"""
    out = set()
    for spec in SCHEMA.values():
        out.update(spec)
    return out


class ProtocolError(ValueError):
    """不合格的包：整包拒收，reason 是給人看的繁體中文原因。"""

    def __init__(self, reason: str, status: int = 400):
        super().__init__(reason)
        self.reason = reason
        self.status = status


# ── 解析 ─────────────────────────────────────────────────
def _no_dup(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ProtocolError(f"JSON 裡字段 {k!r} 重複")
        out[k] = v
    return out


def _no_const(name):
    raise ProtocolError(f"JSON 裡不許出現 {name}")


def parse_json(body: bytes) -> dict:
    """嚴格解析：UTF-8、不許重複字段、不許 NaN/Infinity；容忍末尾一個 NUL（MQL4 字符數組結尾）。"""
    if body.endswith(b"\x00"):
        body = body[:-1]
    if b"\x00" in body:
        raise ProtocolError("請求體裡有 NUL 字節")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise ProtocolError("請求體不是 UTF-8") from None
    try:
        obj = json.loads(text, object_pairs_hook=_no_dup, parse_constant=_no_const)
    except ProtocolError:
        raise
    except ValueError as e:
        raise ProtocolError(f"不是有效的 JSON（{e.msg}，第 {e.pos} 字符）") from None
    if not isinstance(obj, dict):
        raise ProtocolError("請求體應是 JSON 對象")
    return obj


# ── 類型與結構 ─────────────────────────────────────────────
def _check_type(v, typ: str, where: str):
    if typ == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            raise ProtocolError(f"{where} 應是整數")
    elif typ == "float":
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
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
        for i, x in enumerate(v):
            if not isinstance(x, dict):
                raise ProtocolError(f"{where}[{i}] 應是對象")
            _check_obj(x, typ[5:], f"{where}[{i}]")
    else:                                   # pragma: no cover - 表本身寫錯
        raise AssertionError(typ)


def _check_obj(obj: dict, name: str, where: str):
    spec = SCHEMA[name]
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
def _check_time(v: int, where: str):
    if not T_MIN <= v < T_MAX:
        raise ProtocolError(f"{where} 時間超出合理範圍（{v}）")


def _check_sym(s: str, where: str):
    if not SYM_RE.fullmatch(s):
        raise ProtocolError(f"{where} 品種名不合法：{s!r}")


def _check_digits_point(digits: int, point: float, where: str):
    if not 0 <= digits <= 8:
        raise ProtocolError(f"{where} digits 應在 0–8，收到 {digits}")
    if not point > 0 or abs(point - 10.0 ** -digits) > 10.0 ** -digits * 1e-6:
        raise ProtocolError(f"{where} point {point} 與 digits {digits} 不一致（應為 10^-digits）")


def _on_grid(x: float, point: float) -> bool:
    k = x / point
    return abs(k - round(k)) < 1e-3


def _check_envelope(obj: dict):
    if obj["proto"] != PROTO_VERSION:
        raise ProtocolError(f"協議版本 {obj['proto']} 不支持（只支持 {PROTO_VERSION}）")
    if not obj["ea"] or len(obj["ea"]) > 32:
        raise ProtocolError("ea 版本號為空或太長")
    if not obj["source"]["server"].strip():
        raise ProtocolError("source.server（券商服務器名）為空")
    instance = obj["source"].get("instance")
    if instance is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", instance, flags=re.ASCII):
        raise ProtocolError("source.instance 須為 1–32 個安全 ASCII 字符，且以英數字開頭")
    for k in ("server", "gmt", "local"):
        _check_time(obj["times"][k], f"times.{k}")


def validate(kind: str, obj: dict, *, max_bars: int = 1000) -> dict:
    """校驗一個已解析的包；不合格拋 ProtocolError（整包拒收）。返回原對象。"""
    if kind not in ("hello", "bars", "heartbeat"):
        raise ProtocolError("未知的包類型", 404)
    _check_obj(obj, kind, "")
    _check_envelope(obj)
    if kind == "hello":
        syms = obj["symbols"]
        if not 1 <= len(syms) <= MAX_SYMBOLS:
            raise ProtocolError(f"symbols 應有 1–{MAX_SYMBOLS} 個")
        seen = set()
        for i, s in enumerate(syms):
            _check_sym(s["sym"], f"symbols[{i}].sym")
            _check_digits_point(s["digits"], s["point"], f"symbols[{i}]")
            if s["sym"] in seen:
                raise ProtocolError(f"symbols 裡 {s['sym']} 重複")
            seen.add(s["sym"])
        if not 0 <= obj["backfill_days"] <= 60:
            raise ProtocolError("backfill_days 應在 0–60")
    elif kind == "heartbeat":
        if not 0 <= obj["queue"] <= 10_000_000 or not 0 <= obj["dropped"] <= 2**31:
            raise ProtocolError("queue / dropped 超出範圍")
        if len(obj["symbols"]) > MAX_SYMBOLS:
            raise ProtocolError(f"symbols 最多 {MAX_SYMBOLS} 個")
        for i, s in enumerate(obj["symbols"]):
            _check_sym(s["sym"], f"symbols[{i}].sym")
            if s["tick"] != 0:
                _check_time(s["tick"], f"symbols[{i}].tick")
            if not s["bid"] >= 0:
                raise ProtocolError(f"symbols[{i}].bid 不能為負")
            if not 0 <= s["spread"] <= MAX_SPREAD_PTS:
                raise ProtocolError(f"symbols[{i}].spread 超出範圍")
    else:
        _validate_bars(obj, max_bars)
    return obj


def _validate_bars(obj: dict, max_bars: int):
    _check_sym(obj["sym"], "sym")
    digits, point = obj["digits"], obj["point"]
    _check_digits_point(digits, point, "")
    if not 0 <= obj["spread_now"] <= MAX_SPREAD_PTS:
        raise ProtocolError("spread_now 超出範圍")
    bars = obj["bars"]
    if not bars:
        raise ProtocolError("bars 是空的")
    if len(bars) > max_bars:
        raise ProtocolError(f"一包最多 {max_bars} 根，收到 {len(bars)} 根", 413)
    rg = obj["range"]
    _check_time(rg["from"], "range.from")
    _check_time(rg["to"], "range.to")
    prev = None
    for i, b in enumerate(bars):
        w = f"bars[{i}]"
        t = b["t"]
        _check_time(t, f"{w}.t")
        if t % 60:
            raise ProtocolError(f"{w}.t 不是整分鐘（{t}）")
        if prev is not None and t <= prev:
            raise ProtocolError(f"{w}.t 沒有嚴格遞增（{t} ≤ {prev}）")
        prev = t
        o, h, lo, c = b["o"], b["h"], b["l"], b["c"]
        if min(o, h, lo, c) <= 0:
            raise ProtocolError(f"{w} 價格必須為正")
        if h < max(o, c, lo) or lo > min(o, c, h):
            raise ProtocolError(f"{w} OHLC 不自洽（o={o} h={h} l={lo} c={c}）")
        if not all(_on_grid(x, point) for x in (o, h, lo, c)):
            raise ProtocolError(f"{w} 價格不在 point={point} 的格子上")
        if not 0 <= b["v"] <= MAX_TICKS:
            raise ProtocolError(f"{w}.v 超出範圍")
        if b["bf"] not in (0, 1):
            raise ProtocolError(f"{w}.bf 只能是 0 或 1")
        if b["bf"] == 0:
            if "off" not in b or "sp" not in b:
                raise ProtocolError(f"{w} 是實時根，必須帶 off 和 sp")
            if abs(b["off"]) > MAX_OFFSET_S:
                raise ProtocolError(f"{w}.off 超出範圍（{b['off']} 秒）")
            sp = b["sp"]
            if not 1 <= sp["n"] <= 100_000:
                raise ProtocolError(f"{w}.sp.n 應 ≥ 1")
            if not 0 <= sp["c"] <= sp["max"] <= MAX_SPREAD_PTS:
                raise ProtocolError(f"{w}.sp 應滿足 0 ≤ c ≤ max")
            if not 0 <= sp["avg"] <= sp["max"] + 1e-9:
                raise ProtocolError(f"{w}.sp.avg 應在 0 至 max 之間")
        elif "off" in b or "sp" in b:
            raise ProtocolError(f"{w} 是補發根，不許帶 off / sp")
    if not rg["from"] <= bars[0]["t"] or rg["to"] != bars[-1]["t"]:
        raise ProtocolError("range 與 bars 不符：from 應 ≤ 第一根的 t，to 應 = 最後一根的 t")
    if rg["to"] - rg["from"] > 400 * 86400:
        raise ProtocolError("range 跨度過大")
