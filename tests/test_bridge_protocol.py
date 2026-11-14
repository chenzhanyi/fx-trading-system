"""橋接協議：校驗器（好包、各類壞包）、文檔字段表、EA 源碼的字段名與只讀性。"""
import json
import re
from pathlib import Path

import pytest

from fx.bridge import protocol as P
from fx.data.config import ROOT

EA = ROOT / "mt4" / "FxBridgeEA.mq4"
DOC = ROOT / "docs" / "橋接協議.md"
T0 = 1794405600          # 2026-11-12 某個整分鐘（服務器時間）


# ── 照 EA 的拼法手工構造的包 ───────────────────────────────
# 下面幾個函數按 FxBridgeEA.mq4 裡 Envelope()、SendHello()、SendBars()、SendHeartbeat() 拼字符串的順序和字段逐一寫成，
# 數值格式也一樣（價格 DoubleToString(x, digits)、平均點差 2 位小數、布爾 true/false）。
def ea_envelope(server="Broker-Demo01", company="Broker Ltd", tc=T0 + 7200, gmt=T0, local=T0 + 28800):
    s = '"proto":1,"ea":' + json.dumps("1.0")
    s += ',"source":{"server":' + json.dumps(server) + ',"company":' + json.dumps(company) + "}"
    s += ',"times":{"server":' + str(tc) + ',"gmt":' + str(gmt) + ',"local":' + str(local) + "}"
    return s


def ea_hello(syms=(("EURUSD", 5), ("XAUUSD", 2)), days=7):
    parts = [('{"sym":' + json.dumps(s) + ',"digits":' + str(d) + ',"point":' + f"{10 ** -d:.{d}f}" + "}") for s, d in syms]
    return "{" + ea_envelope() + ',"symbols":[' + ",".join(parts) + '],"backfill_days":' + str(days) + "}"


def ea_bar(t, o, h, l, c, v, digits=5, live=None):
    b = ('{"t":' + str(t) + ',"o":' + f"{o:.{digits}f}" + ',"h":' + f"{h:.{digits}f}" + ',"l":' + f"{l:.{digits}f}"
         + ',"c":' + f"{c:.{digits}f}" + ',"v":' + str(v))
    if live:
        off, sc, smax, savg, n = live
        b += ',"bf":0,"off":' + str(off) + ',"sp":{"c":' + str(sc) + ',"max":' + str(smax) + ',"avg":' + f"{savg:.2f}" + ',"n":' + str(n) + "}}"
    else:
        b += ',"bf":1}'
    return b


def ea_bars(bars_json, first_t, last_t, sym="EURUSD", digits=5, spread_now=8):
    return ("{" + ea_envelope() + ',"sym":' + json.dumps(sym) + ',"digits":' + str(digits) + ',"point":' + f"{10 ** -digits:.{digits}f}"
            + ',"spread_now":' + str(spread_now) + ',"range":{"from":' + str(first_t) + ',"to":' + str(last_t) + "}"
            + ',"bars":[' + ",".join(bars_json) + "]}")


def ea_heartbeat(connected=True):
    syms = '{"sym":"EURUSD","tick":' + str(T0 + 7199) + ',"bid":1.08027,"spread":8}'
    return "{" + ea_envelope() + ',"connected":' + ("true" if connected else "false") + ',"queue":3,"dropped":0,"symbols":[' + syms + "]}"


def good_bars():
    b = [ea_bar(T0 + 7200, 1.08012, 1.0802, 1.08001, 1.08015, 37),
         ea_bar(T0 + 7260, 1.08015, 1.08031, 1.0801, 1.08027, 52, live=(7200, 8, 12, 8.45, 60))]
    return ea_bars(b, T0 + 7200, T0 + 7260)


def ok(kind, text, **kw):
    return P.validate(kind, P.parse_json(text.encode("utf-8")), **kw)


def test_ea_style_packets_pass():
    ok("hello", ea_hello())
    ok("bars", good_bars())
    ok("heartbeat", ea_heartbeat())
    ok("heartbeat", ea_heartbeat(connected=False))


def test_trailing_nul_tolerated_but_not_inside():
    P.parse_json(good_bars().encode() + b"\x00")
    with pytest.raises(P.ProtocolError):
        P.parse_json(b'{"a":1}\x00\x00')


def test_doc_samples_pass():
    blocks = re.findall(r"```json\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    kinds = ["hello", "bars", "heartbeat"]
    assert len(blocks) == 3
    for kind, b in zip(kinds, blocks):
        ok(kind, b)


def _mut(text, fn):
    obj = json.loads(text)
    fn(obj)
    return json.dumps(obj)


def _bar(o, i=0):
    return o["bars"][i]


BAD_BARS = [
    ("壞 JSON", lambda s: s[:-5]),
    ("重複字段", lambda s: s.replace('"proto":1,', '"proto":1,"proto":1,', 1)),
    ("NaN", lambda s: s.replace('"o":1.08012', '"o":NaN', 1)),
    ("協議外字段", lambda s: _mut(s, lambda o: o.update(account=123))),
    ("bar 裡協議外字段", lambda s: _mut(s, lambda o: _bar(o).update(balance=1))),
    ("缺字段", lambda s: _mut(s, lambda o: o.pop("spread_now"))),
    ("缺 times.gmt", lambda s: _mut(s, lambda o: o["times"].pop("gmt"))),
    ("價格是字符串", lambda s: _mut(s, lambda o: _bar(o).update(o="1.08012"))),
    ("整數字段給小數", lambda s: _mut(s, lambda o: _bar(o).update(v=3.0))),
    ("布爾當整數", lambda s: _mut(s, lambda o: _bar(o).update(bf=True))),
    ("協議版本", lambda s: _mut(s, lambda o: o.update(proto=2))),
    ("OHLC 不自洽", lambda s: _mut(s, lambda o: _bar(o).update(h=1.07))),
    ("低於開盤以上", lambda s: _mut(s, lambda o: _bar(o).update(l=1.0802))),
    ("負價", lambda s: _mut(s, lambda o: _bar(o).update(l=-1.0))),
    ("時間不遞增", lambda s: _mut(s, lambda o: _bar(o, 1).update(t=_bar(o)["t"]))),
    ("不是整分鐘", lambda s: _mut(s, lambda o: _bar(o).update(t=_bar(o)["t"] + 1))),
    ("時間太早", lambda s: _mut(s, lambda o: o["times"].update(server=1000))),
    ("實時根缺點差", lambda s: _mut(s, lambda o: _bar(o, 1).pop("sp"))),
    ("補發根帶 off", lambda s: _mut(s, lambda o: _bar(o).update(off=7200))),
    ("點差收盤大於最大", lambda s: _mut(s, lambda o: _bar(o, 1)["sp"].update(c=20))),
    ("平均大於最大", lambda s: _mut(s, lambda o: _bar(o, 1)["sp"].update(avg=13.0))),
    ("採樣次數 0", lambda s: _mut(s, lambda o: _bar(o, 1)["sp"].update(n=0))),
    ("off 離譜", lambda s: _mut(s, lambda o: _bar(o, 1).update(off=100000))),
    ("point 與 digits 不符", lambda s: _mut(s, lambda o: o.update(point=0.0001))),
    ("價格不在格子上", lambda s: _mut(s, lambda o: _bar(o).update(c=1.080155))),
    ("range.to 不等於最後一根", lambda s: _mut(s, lambda o: o["range"].update(to=o["range"]["to"] + 60))),
    ("range.from 晚於第一根", lambda s: _mut(s, lambda o: o["range"].update(**{"from": o["range"]["from"] + 60}))),
    ("品種名不合法", lambda s: _mut(s, lambda o: o.update(sym="EUR USD"))),
    ("控制字符", lambda s: _mut(s, lambda o: o["source"].update(server="a\nb"))),
    ("空 bars", lambda s: _mut(s, lambda o: o.update(bars=[]))),
    ("source.server 空", lambda s: _mut(s, lambda o: o["source"].update(server="  "))),
    ("source.instance 空", lambda s: _mut(s, lambda o: o["source"].update(instance=""))),
    ("source.instance 非安全字符", lambda s: _mut(s, lambda o: o["source"].update(instance="office 台灣"))),
    ("source.instance 過長", lambda s: _mut(s, lambda o: o["source"].update(instance="x" * 33))),
    ("source.instance 類型錯誤", lambda s: _mut(s, lambda o: o["source"].update(instance=3))),
    ("不是對象", lambda s: "[1,2]"),
    ("bf=2", lambda s: _mut(s, lambda o: _bar(o).update(bf=2))),
]


@pytest.mark.parametrize("name,fn", BAD_BARS, ids=[x[0] for x in BAD_BARS])
def test_bad_bars_rejected(name, fn):
    with pytest.raises(P.ProtocolError) as e:
        ok("bars", fn(good_bars()))
    assert e.value.reason


def test_too_many_bars_is_413():
    bars = [ea_bar(T0 + 60 * i, 1.1, 1.1, 1.1, 1.1, 1) for i in range(11)]
    with pytest.raises(P.ProtocolError) as e:
        ok("bars", ea_bars(bars, T0, T0 + 600), max_bars=10)
    assert e.value.status == 413
    ok("bars", ea_bars(bars[:10], T0, T0 + 540), max_bars=10)


@pytest.mark.parametrize("fn", [
    lambda o: o["symbols"].append(dict(o["symbols"][0])),          # 重複品種
    lambda o: o.update(symbols=[]),
    lambda o: o.update(backfill_days=61),
    lambda o: o["symbols"][0].update(digits=9),
    lambda o: o["symbols"][0].update(point=0.001),
])
def test_bad_hello(fn):
    with pytest.raises(P.ProtocolError):
        ok("hello", _mut(ea_hello(), fn))


@pytest.mark.parametrize("fn", [
    lambda o: o.update(connected=1),                                # 不是布爾
    lambda o: o.update(queue=-1),
    lambda o: o["symbols"][0].update(spread=-3),
    lambda o: o.update(balance=100.0),                              # 賬戶信息不在協議裡
])
def test_bad_heartbeat(fn):
    with pytest.raises(P.ProtocolError):
        ok("heartbeat", _mut(ea_heartbeat(), fn))


# ── 文檔與 EA 源碼的一致性 ───────────────────────────────
def test_doc_field_tables_match_schema():
    text = DOC.read_text(encoding="utf-8")
    for name, spec in P.SCHEMA.items():
        m = re.search(rf"^### {re.escape(name)}\n(.*?)(?=^### |^## |\Z)", text, re.S | re.M)
        assert m, f"文檔缺「### {name}」"
        rows = re.findall(r"^\| `([A-Za-z_]+)` \| ([^|]+) \| (是|否) \|", m.group(1), re.M)
        assert {r[0] for r in rows} == set(spec), name
        for f, _, req in rows:
            assert (req == "是") == spec[f][1], f"{name}.{f} 必填與否不一致"
    for path in P.PATHS:
        assert f"`POST {path}`" in text


def _ea_code_without_comments() -> str:
    src = EA.read_text(encoding="utf-8-sig")
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(re.sub(r"//.*$", "", ln) for ln in src.splitlines())


def test_ea_field_names_match_protocol():
    src = EA.read_text(encoding="utf-8-sig")
    used = set(re.findall(r'\\"([A-Za-z_]+)\\":', src))
    assert used == P.request_keys() | P.RESPONSE_KEYS_READ_BY_EA
    for path in P.PATHS:
        assert f'"{path}"' in src
    assert P.TOKEN_HEADER in src


TRADE_FUNCS = ["OrderSend", "OrderModify", "OrderClose", "OrderCloseBy", "OrderDelete", "OrderSelect", "OrdersTotal",
               "OrdersHistoryTotal", "OrderTicket", "OrderLots", "OrderProfit"]
PRIVACY_FUNCS = ["AccountNumber", "AccountName", "AccountBalance", "AccountEquity", "AccountProfit", "AccountMargin",
                 "AccountFreeMargin", "AccountCredit", "AccountLeverage", "AccountInfoDouble", "AccountInfoInteger",
                 "AccountInfoString"]
POPUP_FUNCS = ["Alert", "MessageBox", "SendMail", "SendNotification", "PlaySound", "SendFTP"]


def test_ea_has_no_trading_privacy_or_popup_calls():
    code = _ea_code_without_comments()
    for f in TRADE_FUNCS + PRIVACY_FUNCS + POPUP_FUNCS:
        assert not re.search(rf"\b{f}\b", code), f"EA 源碼裡出現了 {f}"
    assert "#import" not in code and ".dll" not in code.lower()
    # 只用這兩個賬戶函數（只識別數據來源）
    assert set(re.findall(r"\bAccount[A-Za-z]+\b", code)) == {"AccountServer", "AccountCompany"}


def test_source_instance_is_optional_and_validated():
    ok("hello", ea_hello())
    instance = _mut(ea_hello(), lambda o: o["source"].update(instance="office-rf65f5l"))
    ok("hello", instance)


def test_ea_trade_scan_would_catch_a_trade_call(tmp_path):
    """防假綠：往源碼副本裡塞一個 OrderSend，掃描必須報出來。"""
    code = _ea_code_without_comments().replace("void OnTick()\n  {", "void OnTick()\n  {\n   OrderSend(Symbol(),0,0.01,Ask,3,0,0);")
    assert re.search(r"\bOrderSend\b", code)


def test_ea_timer_and_webrequest_shapes():
    code = _ea_code_without_comments()
    assert "EventSetTimer(1)" in code and "EventKillTimer()" in code and "void OnTimer()" in code
    # WebRequest 用帶自定義頭的重載（7 個參數）
    m = re.search(r"WebRequest\(([^;]*)\);", code)
    assert m and m.group(1).count(",") == 6
    # 去掉 StringToCharArray 拷進去的結尾 0
    assert "CP_UTF8" in code and "ArrayResize(data, n - 1)" in code
    assert EA.read_bytes().startswith(b"\xef\xbb\xbf")         # UTF-8 帶 BOM，MetaEditor 才認得中文
