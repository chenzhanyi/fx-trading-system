"""橋接協議 v2（下單）：校驗器、文檔字段表、下單 EA 源碼的字段名與規則形狀；SSH 轉接對 v2 的分流。"""
import base64
import copy
import json
import re
import threading

import pytest

from fx.bridge import protocol as P1, protocol_v2 as P, sshrelay
from fx.data.config import ROOT
from fx.live.sim_broker import Clock, SimBroker, SimLink, SimOrderEA, SimTerminal

EA = ROOT / "mt4" / "FxOrderEA.mq4"
READONLY_EA = ROOT / "mt4" / "FxBridgeEA.mq4"
DOC = ROOT / "docs" / "橋接協議.md"


def _ea():
    clock = Clock()
    broker = SimBroker(clock)
    ea = SimOrderEA(SimTerminal(broker), SimLink(1, clock), clock)
    broker.order_send("EURUSD", 0, 0.01, broker.symbols["EURUSD"]["ask"], 3, 1.07, 1.09, "fx2:0123456789abcdef:aa", 5)
    return ea


def test_sim_ea_packets_pass_validation():
    ea = _ea()
    P.validate("book", ea.book("init"))
    P.validate("commands", {**ea.envelope(), "max": 1})
    r = ea._result({"cid": "0123456789abcdef", "op": "open"}, "done", 0, "", 1, 0, 1.08, 0.01)
    P.validate("results", {**ea.envelope(), "results": [r]})


def _bad(kind, obj, mutate):
    o = copy.deepcopy(obj)
    mutate(o)
    with pytest.raises(P.ProtocolError):
        P.validate(kind, o)


@pytest.mark.parametrize("mutate", [
    lambda o: o.update(proto=1),
    lambda o: o["account"].update(trade_mode="live"),
    lambda o: o["account"].update(login=0),
    lambda o: o.update(boot="x"),
    lambda o: o.update(extra=1),
    lambda o: o["orders"][0].update(type=6),
    lambda o: o["orders"][0].update(lots=0),
    lambda o: o["orders"].append(dict(o["orders"][0])),
    lambda o: o["symbols"][0].update(lot_min=0),
    lambda o: o["symbols"][0].update(point=0.001),
    lambda o: o["done"].append({"cid": "XYZ", "status": "done", "err": 0, "ticket": 0}),
    lambda o: o["terminal"].update(guard_ok=1),
    lambda o: o.update(reason="whatever"),
])
def test_bad_books_rejected(mutate):
    _bad("book", _ea().book("init"), mutate)


def test_bad_results_and_commands_rejected():
    ea = _ea()
    r = ea._result({"cid": "0123456789abcdef", "op": "open"}, "done", 0)
    _bad("results", {**ea.envelope(), "results": [r]}, lambda o: o["results"][0].update(err=130))
    _bad("results", {**ea.envelope(), "results": [r]}, lambda o: o["results"][0].update(status="ok"))
    _bad("results", {**ea.envelope(), "results": []}, lambda o: None)
    _bad("commands", {**ea.envelope(), "max": 0}, lambda o: None)
    good = {"cid": "0123456789abcdef", "op": "open", "sym": "EURUSD", "type": 0, "lots": 0.01, "price": 0.0,
            "sl": 1.07, "tp": 0.0, "magic": 5, "comment": "fx2:0123456789abcdef:aa", "ticket": 0,
            "not_after": 1796000000}
    P.validate_command(good)
    for bad in ({"sl": 0.0}, {"type": 2}, {"ticket": 5}, {"comment": "has space"}, {"op": "hedge"},
                {"comment": "x" * 32}, {"magic": 0}):
        with pytest.raises(P.ProtocolError):
            P.validate_command({**good, **bad})


def test_v1_paths_and_validation_untouched():
    assert P1.PROTO_VERSION == 1 and set(P1.PATHS) == {"/bridge/v1/hello", "/bridge/v1/bars", "/bridge/v1/heartbeat"}
    assert not set(P.PATHS) & set(P1.PATHS)


# ── 文檔與 EA 源碼 ─────────────────────────────────────
def test_doc_v2_tables_match_schema():
    text = DOC.read_text(encoding="utf-8")
    for name, spec in {**P.SCHEMA, **P.RESPONSE_SCHEMA}.items():
        m = re.search(rf"^### v2\.{re.escape(name)}\n(.*?)(?=^### |^## |^# |\Z)", text, re.S | re.M)
        assert m, f"文檔缺「### v2.{name}」"
        rows = re.findall(r"^\| `([A-Za-z_]+)` \| ([^|]+) \| (是|否) \|", m.group(1), re.M)
        assert {r[0] for r in rows} == set(spec), name
        for f, _, req in rows:
            assert (req == "是") == spec[f][1], f"{name}.{f}"
    for path in P.PATHS:
        assert f"`POST {path}`" in text


def test_doc_v2_samples_pass():
    blocks = re.findall(r"```jsonc\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    assert len(blocks) == 2
    P.validate("commands", P.parse_json(blocks[0].encode()))
    reply = json.loads(blocks[1])
    assert set(reply) == set(P.RESPONSE_SCHEMA["commands_reply"])
    for c in reply["commands"]:
        P.validate_command(c)


def _code(path):
    src = path.read_text(encoding="utf-8-sig")
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(re.sub(r"//.*$", "", ln) for ln in src.splitlines())


def test_order_ea_field_names_match_protocol():
    src = EA.read_text(encoding="utf-8-sig")
    used = set(re.findall(r'\\"([A-Za-z_]+)\\":', src))
    optional = {k for spec in P.SCHEMA.values() for k, (_, req, _) in spec.items() if not req}
    assert used <= P.request_keys() | P.RESPONSE_KEYS_READ_BY_EA, used - P.request_keys() - P.RESPONSE_KEYS_READ_BY_EA
    assert (P.request_keys() - optional) | P.RESPONSE_KEYS_READ_BY_EA <= used
    for path in P.PATHS:
        assert f'"{path}"' in src
    assert P.TOKEN_HEADER in src
    assert EA.read_bytes().startswith(b"\xef\xbb\xbf")


def test_order_ea_rules_shape():
    code = _code(EA)
    assert "IsDemo()" in code and "AccountNumber() == InpLogin" in code and "AccountServer() == InpServer" in code
    assert "TimeGMT() > notAfter" in code                       # 期限
    assert "FindDone(cid)" in code and "FindByComment(cid)" in code      # 兩重去重
    assert re.search(r"err == 4 \|\| err == 135 \|\| err == 136 \|\| err == 138 \|\| err == 146", code)
    assert "RefreshRates()" in code
    assert "#import" not in code and ".dll" not in code.lower()
    for f in ("Alert", "MessageBox", "SendMail", "SendNotification"):
        assert not re.search(rf"\b{f}\b", code)
    m = re.search(r"WebRequest\(([^;]*)\);", code)
    assert m and m.group(1).count(",") == 6
    # 只讀 EA 仍然不含任何下單函數（v1 的掃描另有測試）
    assert not re.search(r"\bOrderSend\b", _code(READONLY_EA))


# ── SSH 轉接：v2 送到網關端口、v1 照舊 ─────────────────────
def test_relay_routes_v2_kinds_to_gateway_port(monkeypatch):
    seen = []

    class Conn:
        def __init__(self, host, port, timeout):
            seen.append(port)

        def request(self, method, path, body, headers):
            seen.append(path)

        def getresponse(self):
            class R:
                status = 200

                def read(self, n):
                    return b'{"ok":true,"commands":[]}'
            return R()

        def close(self):
            pass

    monkeypatch.setattr(sshrelay.http.client, "HTTPConnection", Conn)
    ea = _ea()
    body = json.dumps({**ea.envelope(), "max": 1}).encode()
    wire = {"v": 1, "type": "v2_commands", "phase": "request", "id": 1, "token": "t",
            "body": base64.b64encode(body).decode()}
    resp = sshrelay.dispatch_request(wire)
    assert resp["status"] == 200 and seen == [sshrelay.GATEWAY_PORT, "/bridge/v2/commands"]
    bad = {**wire, "id": 2, "body": base64.b64encode(json.dumps({**ea.envelope(), "max": 0}).encode()).decode()}
    assert sshrelay.dispatch_request(bad)["status"] == 400        # 先校驗再轉
    assert len(seen) == 2


def test_windows_relay_accepts_v2_paths():
    import importlib.util
    spec = importlib.util.spec_from_file_location("m", ROOT / "mt4" / "http80_relay.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert {p: k for p, k in m.PATH_KIND.items() if p.startswith("/bridge/v2/")} == \
        {p: "v2_" + p.rsplit("/", 1)[1] for p in P.PATHS}
    assert set(sshrelay.V2_PATHS.values()) == set(P.PATHS)


def test_gateway_http_rejects_bad_token_and_browser(tmp_path):
    import http.client
    from live_gateway_rig import Rig, TOKEN
    rig = Rig(tmp_path)
    try:
        def post(headers, path="/bridge/v2/book", body=b"{}"):
            c = http.client.HTTPConnection("127.0.0.1", rig.port, timeout=3)
            c.request("POST", path, body=body, headers={"Content-Type": "application/json", **headers})
            st = c.getresponse().status
            c.close()
            return st
        assert post({}) == 401
        assert post({P.TOKEN_HEADER: "wrong"}) == 401
        assert post({P.TOKEN_HEADER: TOKEN, "Origin": "http://x"}) == 403
        assert post({P.TOKEN_HEADER: TOKEN}, path="/bridge/v1/hello") == 404
        assert post({P.TOKEN_HEADER: TOKEN}) == 400                 # 空對象：校驗不過
        c = http.client.HTTPConnection("127.0.0.1", rig.port, timeout=3)
        c.request("GET", "/")
        assert c.getresponse().status == 200
    finally:
        rig.close()



def test_order_modify_records_the_broker_error_once_before_handling_no_change():
    assert EA.read_bytes().startswith(b"\xef\xbb\xbf")
    source = EA.read_text(encoding="utf-8-sig")
    loop = source.split("for(int attempt = 0;", 1)[1].split("if(!RetryCode(err))", 1)[0]
    assert loop.count("GetLastError()") == 1
    assert loop.index("OrderModify(") < loop.index("err = GetLastError()") < loop.index("無變化")
    assert re.search(r'if\s*\(op == "modify" && err == 1\)\s*\{?\s*Finish\(cid, op, "done", 0, "無變化"', loop)
    assert 'Finish(cid, op, "rejected", err,' in source
