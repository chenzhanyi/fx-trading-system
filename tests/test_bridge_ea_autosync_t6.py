"""T6 專項測試：FxBridgeEA.mq4 v1.04 自動從接收端同步採集品種清單、無損隊列遷移與防死循環。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pytest

from fx.bridge import collection, protocol as P
from fx.bridge.receiver import BridgeConfig, Receiver
from fx.data import config
from fx.data.config import ROOT

EA = ROOT / "mt4" / "FxBridgeEA.mq4"
DOC = ROOT / "docs" / "橋接協議.md"

BASE_SYMS = {"EURUSD": config.symbol("EURUSD"), "XAUUSD": config.symbol("XAUUSD")}
OFF = 7200
MAX_SYMS = 32


class Clock:
    def __init__(self, t: float):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t


# ── 1. 靜態源碼與文檔結構檢查 ───────────────────────────────────────────
def _ea_code_without_comments() -> str:
    src = EA.read_text(encoding="utf-8-sig")
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(re.sub(r"//.*$", "", ln) for ln in src.splitlines())


def _extract_func(code: str, pattern: str) -> str:
    m = re.search(pattern, code)
    assert m, f"找不到函數：{pattern}"
    start = m.start()
    brace = code.find("{", m.end())
    assert brace >= 0
    depth = 0
    for i in range(brace, len(code)):
        ch = code[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return code[start:i + 1]
    raise AssertionError(f"括號未閉合：{pattern}")


def test_ea_v104_static_structure_and_safety():
    raw = EA.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "FxBridgeEA.mq4 必須保留 UTF-8 BOM"

    src = raw.decode("utf-8-sig")
    code = _ea_code_without_comments()

    # 版本與輸入參數
    assert re.search(r'#property\s+version\s+"1\.04"', src)
    assert re.search(r'#define\s+EA_VERSION\s+"1\.04"', src)
    assert re.search(r"input\s+bool\s+InpAutoSyncSymbols\s*=\s*true\s*;", code)
    assert re.search(r'input\s+string\s+InpSymbolSuffix\s*=\s*""\s*;', code)
    assert re.search(r'string\s+g_symbolsRev\s*=\s*""\s*;', code)

    # 只讀安全鐵律：無禁用交易／隱私／彈窗／DLL
    forbidden = (
        "OrderSend", "OrderModify", "OrderClose", "OrderCloseBy", "OrderDelete",
        "OrderSelect", "OrdersTotal", "OrdersHistoryTotal", "OrderTicket", "OrderLots", "OrderProfit",
        "AccountNumber", "AccountName", "AccountBalance", "AccountEquity", "AccountProfit",
        "AccountMargin", "AccountFreeMargin", "AccountCredit", "AccountLeverage",
        "AccountInfoDouble", "AccountInfoInteger", "AccountInfoString",
        "Alert", "MessageBox", "SendMail", "SendNotification", "PlaySound", "SendFTP",
    )
    for fn in forbidden:
        assert not re.search(rf"\b{fn}\b", code), f"禁用函數出現在源碼中：{fn}"
    assert "#import" not in code and ".dll" not in code.lower()
    assert set(re.findall(r"\bAccount[A-Za-z]+\b", code)) == {"AccountServer", "AccountCompany"}

    # 協議回應鍵集合嚴格對齊
    assert P.RESPONSE_KEYS_READ_BY_EA == {"need", "wanted_symbols", "symbols_rev"}
    used_keys = set(re.findall(r'\\"([A-Za-z_]+)\\":', src))
    assert used_keys == P.request_keys() | P.RESPONSE_KEYS_READ_BY_EA

    # 防無限 hello 迴圈：SyncWantedSymbols 必須在判斷 validN == 0 / SameSymbolList / ApplySymbolList 前記下 g_symbolsRev = rev
    sync_body = _extract_func(code, r"void\s+SyncWantedSymbols\b")
    pos_rev = sync_body.find("g_symbolsRev = rev;")
    pos_empty = sync_body.find("if(validN == 0)")
    pos_apply = sync_body.find("ApplySymbolList(")
    assert pos_rev > 0 and pos_empty > pos_rev and pos_apply > pos_rev
    assert "if(addedNew)" in sync_body and "g_needHello = true;" in sync_body

    # 環形隊列無損遷移：ApplySymbolList 必須先拷貝到臨時陣列再寫回 g_q*
    apply_body = _extract_func(code, r"bool\s+ApplySymbolList\b")
    for field in ("g_digits", "g_point", "g_active", "g_cursor", "g_formT",
                  "g_sCnt", "g_sMax", "g_sSum", "g_sLast", "g_qHead", "g_qCnt",
                  "g_qT", "g_qC", "g_qMx", "g_qAvg", "g_qN", "g_qOff"):
        assert field in apply_body, f"ApplySymbolList 缺少遷移欄位：{field}"
    assert "nQT[newBase + q]" in apply_body and "g_qT[oldBase + q]" in apply_body

    # SendHello 與 SendHeartbeat 成功後皆呼叫 SyncWantedSymbols
    hello_body = _extract_func(code, r"bool\s+SendHello\b")
    hb_body = _extract_func(code, r"void\s+SendHeartbeat\b")
    assert "SyncWantedSymbols(resp, true);" in hello_body
    assert "SyncWantedSymbols(resp, false);" in hb_body
    assert hello_body.find("g_needHello = false;") < hello_body.find("SyncWantedSymbols(resp, true);")

    # 文檔說明同步更新，且仍保持恰好 3 個 ```json 樣例區塊
    doc_text = DOC.read_text(encoding="utf-8")
    assert len(re.findall(r"```json\n(.*?)```", doc_text, re.S)) == 3
    assert "wanted_symbols" in doc_text and "symbols_rev" in doc_text and "InpAutoSyncSymbols" in doc_text


# ── 2. 忠實復刻 FxBridgeEA.mq4 v1.04 解析器與狀態機 ─────────────────────
def json_skip_ws(js: str, pos: int) -> int:
    n = len(js)
    while pos < n and js[pos] in (" ", "\t", "\r", "\n"):
        pos += 1
    return pos


def json_read_string(js: str, pos: int) -> tuple[bool, int, str]:
    n = len(js)
    pos = json_skip_ws(js, pos)
    if pos >= n or js[pos] != '"':
        return False, pos, ""
    pos += 1
    out: list[str] = []
    while pos < n:
        ch = js[pos]
        pos += 1
        if ch == '"':
            return True, pos, "".join(out)
        if ch == "\\":
            if pos >= n:
                return False, pos, ""
            esc = js[pos]
            pos += 1
            if esc in ('"', "\\", "/"):
                out.append(esc)
            elif esc == "t":
                out.append("\t")
            elif esc == "n":
                out.append("\n")
            elif esc == "r":
                out.append("\r")
            else:
                out.append(esc)
        else:
            out.append(ch)
    return False, pos, ""


def json_str_field(js: str, key_lit: str) -> str:
    p = js.find(key_lit)
    if p < 0:
        return ""
    ok, _, val = json_read_string(js, p + len(key_lit))
    return val if ok else ""


def json_wanted_symbols(js: str) -> tuple[int, list[str]]:
    key = '"wanted_symbols":'
    p = js.find(key)
    if p < 0:
        return -1, []
    n = len(js)
    pos = json_skip_ws(js, p + len(key))
    if pos >= n or js[pos] != "[":
        return -1, []
    pos += 1
    out: list[str] = []
    while pos < n:
        pos = json_skip_ws(js, pos)
        if pos >= n:
            return -1, []
        ch = js[pos]
        if ch == "]":
            return len(out), out
        if len(out) > 0:
            if ch != ",":
                return -1, []
            pos = json_skip_ws(js, pos + 1)
            if pos >= n:
                return -1, []
        ok, pos, elem = json_read_string(js, pos)
        if not ok:
            return -1, []
        if len(out) < MAX_SYMS:
            out.append(elem)
    return -1, []


def json_need(js: str, sym: str) -> int:
    p = js.find('"need":')
    if p < 0:
        return -1
    p_open = js.find("{", p)
    if p_open < 0:
        return -1
    p_close = js.find("}", p_open)
    if p_close < 0:
        return -1
    key = '"' + sym.replace("\\", "\\\\").replace('"', '\\"') + '":'
    k = js.find(key, p_open)
    if k < 0 or k > p_close:
        return -1
    num = []
    for ch in js[k + len(key):p_close]:
        if ch == " ":
            continue
        if "0" <= ch <= "9":
            num.append(ch)
        else:
            break
    return int("".join(num)) if num else -1


def test_ea_json_parsers_edge_cases():
    resp = '{"ok":true,"need":{"EURUSD":0},"wanted_symbols":["EURUSD","XAUUSD","GBPUSD"],"symbols_rev":"0123456789ab"}'
    assert json_str_field(resp, '"symbols_rev":') == "0123456789ab"
    cnt, syms = json_wanted_symbols(resp)
    assert cnt == 3 and syms == ["EURUSD", "XAUUSD", "GBPUSD"]

    # 帶空白與轉義字元
    spaced = '{ "symbols_rev" : "rev\\"1\\\\x" , "wanted_symbols" : [ "EURUSD" , "USDJPY.m" ] }'
    assert json_str_field(spaced.replace(' "symbols_rev" :', '"symbols_rev":'), '"symbols_rev":') == 'rev"1\\x'
    cnt2, syms2 = json_wanted_symbols('{"wanted_symbols": [ "EURUSD" , "USDJPY.m" ]}')
    assert cnt2 == 2 and syms2 == ["EURUSD", "USDJPY.m"]

    # 舊版接收端缺少鍵 → 回傳 -1 / ""
    legacy = '{"ok":true,"need":{}}'
    assert json_str_field(legacy, '"symbols_rev":') == ""
    assert json_wanted_symbols(legacy) == (-1, [])

    # 空陣列與上限截斷、壞格式
    assert json_wanted_symbols('{"wanted_symbols":[]}') == (0, [])
    many = json.dumps({"wanted_symbols": [f"SYM{i}" for i in range(40)]}, separators=(",", ":"))
    cnt3, syms3 = json_wanted_symbols(many)
    assert cnt3 == MAX_SYMS and len(syms3) == MAX_SYMS
    assert json_wanted_symbols('{"wanted_symbols":["EURUSD",]}') == (-1, [])
    assert json_wanted_symbols('{"wanted_symbols":["EURUSD"') == (-1, [])


class EaV103Client:
    """逐行對照 mt4/FxBridgeEA.mq4 v1.04 的 Python 狀態機，直接對接真實 Receiver.handle。"""

    def __init__(
        self,
        receiver: Receiver,
        broker_specs: dict[str, tuple[int, float]],
        *,
        inp_symbols: str = "EURUSD,XAUUSD",
        inp_auto_sync: bool = True,
        inp_suffix: str = "",
        queue_max: int = 16,
        backfill_days: int = 1,
        heartbeat_sec: int = 10,
        server: str = "FXCM-USDDemo02",
        company: str = "FXCM",
    ):
        self.receiver = receiver
        self.broker_specs = dict(broker_specs)      # broker_sym -> (digits, base_price)
        self.inp_auto_sync = inp_auto_sync
        self.inp_suffix = inp_suffix
        self.g_Q = queue_max
        self.backfill_days = backfill_days
        self.heartbeat_sec = heartbeat_sec
        self.server = server
        self.company = company

        self.g_n = 0
        self.g_sym: list[str] = []
        self.g_digits: list[int] = []
        self.g_point: list[float] = []
        self.g_active: list[bool] = []
        self.g_cursor: list[int] = []
        self.g_symbolsRev = ""

        self.g_formT: list[int] = []
        self.g_sCnt: list[int] = []
        self.g_sMax: list[int] = []
        self.g_sSum: list[float] = []
        self.g_sLast: list[int] = []

        self.g_qHead: list[int] = []
        self.g_qCnt: list[int] = []
        self.g_qT: list[int] = []
        self.g_qC: list[int] = []
        self.g_qMx: list[int] = []
        self.g_qAvg: list[float] = []
        self.g_qN: list[int] = []
        self.g_qOff: list[int] = []
        self.g_dropped = 0

        self.g_needHello = True
        self.g_lastHb = -10**9
        self.hello_calls = 0
        self.hb_calls = 0
        self.bars_calls = 0
        self.logs: list[str] = []

        # 歷史 M1：{broker_sym: {t_server: (o, h, l, c, v)}}
        self.history: dict[str, dict[int, tuple[float, float, float, float, int]]] = {
            b: {} for b in broker_specs
        }
        self.spread_now: dict[str, int] = {b: 10 for b in broker_specs}
        self.gmt_now = 0

        # OnInit
        init_syms = []
        for raw in inp_symbols.split(","):
            s = raw.strip()
            if not s:
                continue
            r = self.resolve_broker_symbol(s)
            if r:
                init_syms.append(r)
        ok, _ = self.apply_symbol_list(init_syms)
        assert ok, "OnInit failed"

    def symbol_select(self, sym: str) -> bool:
        return sym in self.broker_specs

    def resolve_broker_symbol(self, raw: str) -> str:
        if not raw:
            return ""
        if self.symbol_select(raw):
            return raw
        if self.inp_suffix and not raw.endswith(self.inp_suffix):
            alt = raw + self.inp_suffix
            if self.symbol_select(alt):
                return alt
        return ""

    def find_symbol_index(self, sym: str) -> int:
        try:
            return self.g_sym.index(sym)
        except ValueError:
            return -1

    def apply_symbol_list(self, next_syms: list[str]) -> tuple[bool, bool]:
        added_new = False
        dedup: list[str] = []
        for raw in next_syms:
            if len(dedup) >= MAX_SYMS:
                break
            s = raw.strip()
            if s and s not in dedup:
                dedup.append(s)
        new_n = len(dedup)
        if new_n == 0 or self.g_Q <= 0:
            return False, False

        n_digits = [0] * new_n
        n_point = [0.0] * new_n
        n_active = [False] * new_n
        n_cursor = [0] * new_n
        n_form_t = [0] * new_n
        n_s_cnt = [0] * new_n
        n_s_max = [0] * new_n
        n_s_sum = [0.0] * new_n
        n_s_last = [0] * new_n
        n_q_head = [0] * new_n
        n_q_cnt = [0] * new_n

        total_q = new_n * self.g_Q
        n_qt = [0] * total_q
        n_qc = [0] * total_q
        n_qmx = [0] * total_q
        n_qavg = [0.0] * total_q
        n_qn = [0] * total_q
        n_qoff = [0] * total_q

        for i, sym in enumerate(dedup):
            old_idx = self.find_symbol_index(sym)
            if old_idx >= 0:
                n_digits[i] = self.g_digits[old_idx]
                n_point[i] = self.g_point[old_idx]
                n_active[i] = self.g_active[old_idx]
                n_cursor[i] = self.g_cursor[old_idx]
                n_form_t[i] = self.g_formT[old_idx]
                n_s_cnt[i] = self.g_sCnt[old_idx]
                n_s_max[i] = self.g_sMax[old_idx]
                n_s_sum[i] = self.g_sSum[old_idx]
                n_s_last[i] = self.g_sLast[old_idx]
                n_q_head[i] = self.g_qHead[old_idx]
                n_q_cnt[i] = self.g_qCnt[old_idx]
                old_base = old_idx * self.g_Q
                new_base = i * self.g_Q
                for q in range(self.g_Q):
                    n_qt[new_base + q] = self.g_qT[old_base + q]
                    n_qc[new_base + q] = self.g_qC[old_base + q]
                    n_qmx[new_base + q] = self.g_qMx[old_base + q]
                    n_qavg[new_base + q] = self.g_qAvg[old_base + q]
                    n_qn[new_base + q] = self.g_qN[old_base + q]
                    n_qoff[new_base + q] = self.g_qOff[old_base + q]
            else:
                dg = self.broker_specs[sym][0]
                n_digits[i] = dg
                n_point[i] = 10.0 ** -dg
                added_new = True

        self.g_sym = dedup
        self.g_digits = n_digits
        self.g_point = n_point
        self.g_active = n_active
        self.g_cursor = n_cursor
        self.g_formT = n_form_t
        self.g_sCnt = n_s_cnt
        self.g_sMax = n_s_max
        self.g_sSum = n_s_sum
        self.g_sLast = n_s_last
        self.g_qHead = n_q_head
        self.g_qCnt = n_q_cnt
        self.g_qT = n_qt
        self.g_qC = n_qc
        self.g_qMx = n_qmx
        self.g_qAvg = n_qavg
        self.g_qN = n_qn
        self.g_qOff = n_qoff
        self.g_n = new_n
        return True, added_new

    def queue_push(self, i: int, t_srv: int):
        base = i * self.g_Q
        if self.g_qCnt[i] >= self.g_Q:
            self.g_qHead[i] = (self.g_qHead[i] + 1) % self.g_Q
            self.g_qCnt[i] -= 1
            self.g_dropped += 1
        pos = base + (self.g_qHead[i] + self.g_qCnt[i]) % self.g_Q
        self.g_qT[pos] = t_srv
        self.g_qC[pos] = self.g_sLast[i]
        self.g_qMx[pos] = self.g_sMax[i]
        self.g_qAvg[pos] = self.g_sSum[i] / self.g_sCnt[i]
        self.g_qN[pos] = self.g_sCnt[i]
        self.g_qOff[pos] = OFF
        self.g_qCnt[i] += 1

    def queue_find(self, i: int, t_srv: int) -> int:
        base = i * self.g_Q
        for k in range(self.g_qCnt[i]):
            pos = base + (self.g_qHead[i] + k) % self.g_Q
            if self.g_qT[pos] == t_srv:
                return pos
            if self.g_qT[pos] > t_srv:
                return -1
        return -1

    def queue_pop_up_to(self, i: int, t_srv: int):
        base = i * self.g_Q
        while self.g_qCnt[i] > 0:
            pos = base + self.g_qHead[i]
            if self.g_qT[pos] > t_srv:
                break
            self.g_qHead[i] = (self.g_qHead[i] + 1) % self.g_Q
            self.g_qCnt[i] -= 1

    def sample_spread(self, i: int, forming_t_srv: int, sp: int):
        if self.g_formT[i] != forming_t_srv:
            if self.g_formT[i] != 0 and self.g_sCnt[i] > 0:
                self.queue_push(i, self.g_formT[i])
            self.g_formT[i] = forming_t_srv
            self.g_sCnt[i] = 0
            self.g_sMax[i] = 0
            self.g_sSum[i] = 0.0
            self.g_sLast[i] = 0
        self.g_sCnt[i] += 1
        self.g_sSum[i] += sp
        if sp > self.g_sMax[i]:
            self.g_sMax[i] = sp
        self.g_sLast[i] = sp

    def add_bar(self, broker_sym: str, t_srv: int, price: float | None = None, v: int = 12):
        dg, base = self.broker_specs[broker_sym]
        pt = 10.0 ** -dg
        p = round(base if price is None else price, dg)
        self.history[broker_sym][t_srv] = (p, round(p + 2 * pt, dg), round(p - pt, dg), p, v)

    def _envelope(self) -> dict:
        return {
            "proto": 1,
            "ea": "1.04",
            "source": {"server": self.server, "company": self.company},
            "times": {"server": self.gmt_now + OFF, "gmt": self.gmt_now, "local": self.gmt_now + 28800},
        }

    def _post(self, path: str, payload: dict) -> tuple[int, str]:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        st, out = self.receiver.handle(path, raw)
        return st, json.dumps(out, separators=(",", ":"))

    def sync_wanted_symbols(self, resp: str, from_hello: bool):
        if not self.inp_auto_sync:
            return
        rev = json_str_field(resp, '"symbols_rev":')
        if not rev or rev == self.g_symbolsRev:
            return
        raw_n, raw_wanted = json_wanted_symbols(resp)
        if raw_n < 0:
            return
        valid: list[str] = []
        for w in raw_wanted:
            w = w.strip()
            if not w:
                continue
            resolved = self.resolve_broker_symbol(w)
            if not resolved:
                self.logs.append(f"skip:{w}")
                continue
            if resolved not in valid and len(valid) < MAX_SYMS:
                valid.append(resolved)

        # 防無限 hello 迴圈：成功解析該版回應即記錄 rev
        self.g_symbolsRev = rev

        if not valid:
            self.logs.append(f"keep_existing:{rev}")
            return
        if valid == self.g_sym:
            return

        ok, added_new = self.apply_symbol_list(valid)
        if not ok:
            return
        self.logs.append(f"synced:{'hello' if from_hello else 'hb'}:{rev}:{','.join(self.g_sym)}")
        if added_new:
            self.g_needHello = True

    def send_hello(self) -> bool:
        self.hello_calls += 1
        body = {
            **self._envelope(),
            "symbols": [
                {"sym": self.g_sym[i], "digits": self.g_digits[i], "point": round(self.g_point[i], self.g_digits[i])}
                for i in range(self.g_n)
            ],
            "backfill_days": self.backfill_days,
        }
        code, resp = self._post("/bridge/v1/hello", body)
        if code != 200:
            self.g_needHello = True
            return False
        lim = (self.gmt_now + OFF) - self.backfill_days * 86400
        for i in range(self.g_n):
            nd = json_need(resp, self.g_sym[i])
            if nd < 0:
                self.g_active[i] = False
                continue
            self.g_active[i] = True
            t = lim if nd == 0 else nd
            self.g_cursor[i] = lim if t < lim else t
        self.g_needHello = False
        self.sync_wanted_symbols(resp, True)
        return True

    def send_bars(self, i: int) -> int:
        if not self.g_active[i] or self.g_cursor[i] == 0:
            return 0
        sym = self.g_sym[i]
        t0 = ((self.gmt_now + OFF) // 60) * 60
        closed_ts = sorted(t for t in self.history[sym] if self.g_cursor[i] <= t < t0)
        if not closed_ts:
            return 0
        bars = []
        for t in closed_ts:
            o, h, l, c, v = self.history[sym][t]
            b: dict = {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
            pos = self.queue_find(i, t)
            if pos >= 0:
                b["bf"] = 0
                b["off"] = self.g_qOff[pos]
                b["sp"] = {
                    "c": self.g_qC[pos],
                    "max": self.g_qMx[pos],
                    "avg": round(self.g_qAvg[pos], 2),
                    "n": self.g_qN[pos],
                }
            else:
                b["bf"] = 1
            bars.append(b)
        body = {
            **self._envelope(),
            "sym": sym,
            "digits": self.g_digits[i],
            "point": round(self.g_point[i], self.g_digits[i]),
            "spread_now": self.spread_now[sym],
            "range": {"from": min(self.g_cursor[i], closed_ts[0]), "to": closed_ts[-1]},
            "bars": bars,
        }
        self.bars_calls += 1
        code, resp = self._post("/bridge/v1/bars", body)
        assert code == 200, f"bars failed for {sym}: {code} {resp}"
        self.g_cursor[i] = closed_ts[-1] + 60
        self.queue_pop_up_to(i, closed_ts[-1])
        return 1

    def send_heartbeat(self):
        self.hb_calls += 1
        body = {
            **self._envelope(),
            "connected": True,
            "queue": sum(self.g_qCnt),
            "dropped": self.g_dropped,
            "symbols": [
                {
                    "sym": self.g_sym[i],
                    "tick": self.gmt_now + OFF,
                    "bid": self.broker_specs[self.g_sym[i]][1],
                    "spread": self.spread_now[self.g_sym[i]],
                }
                for i in range(self.g_n)
            ],
        }
        code, resp = self._post("/bridge/v1/heartbeat", body)
        assert code == 200, f"heartbeat failed: {code} {resp}"
        self.sync_wanted_symbols(resp, False)

    def on_timer(self, gmt_now: int, *, send_bars: bool = True):
        self.gmt_now = gmt_now
        if self.g_needHello:
            if not self.send_hello():
                return
        if send_bars:
            for i in range(self.g_n):
                if self.g_active[i]:
                    self.send_bars(i)
        if self.gmt_now - self.g_lastHb >= self.heartbeat_sec:
            self.g_lastHb = self.gmt_now
            self.send_heartbeat()


# ── 3. 端到端測試：動態同步、後綴匹配、點差隊列無損保留、防死循環 ───────
def test_e2e_autosync_suffix_queue_preservation_and_no_hello_loop(tmp_path):
    t0 = int(pd.Timestamp("2026-12-16 10:00", tz="UTC").timestamp())
    clock = Clock(t0)
    data_dir = tmp_path / "data"

    # base_symbol_map 含 USDJPY.m 別名（當服務端啟用 USDJPY 時，EA 補後綴 .m 可直接被接收端映射）
    cfg = BridgeConfig(
        symbol_map={"EURUSD": "EURUSD", "XAUUSD": "XAUUSD", "USDJPY.m": "USDJPY"},
        history_check=False,
        backfill_days=1,
    )
    rec = Receiver(
        cfg,
        BASE_SYMS,
        tmp_path / "live",
        tmp_path / "state.json",
        hist_data_dir=data_dir,
        now=clock,
        workstation="windows-office",
    )

    # 券商提供 EURUSD、XAUUSD、GBPUSD、USDJPY.m（故意沒有不帶後綴的 USDJPY，也沒有 AUDUSD / AUDUSD.m）
    broker_specs = {
        "EURUSD": (5, 1.08500),
        "XAUUSD": (2, 2650.00),
        "GBPUSD": (5, 1.27000),
        "USDJPY.m": (3, 153.200),
    }
    ea = EaV103Client(
        rec,
        broker_specs,
        inp_symbols="EURUSD,XAUUSD",
        inp_auto_sync=True,
        inp_suffix=".m",
        queue_max=8,
        heartbeat_sec=10,
    )

    # Step 1：初始啟動 hello（EURUSD, XAUUSD）
    ea.on_timer(t0)
    assert ea.hello_calls == 1
    assert ea.g_sym == ["EURUSD", "XAUUSD"]
    assert ea.g_needHello is False

    # Step 2：在切換清單前，累積 EURUSD 的未發送實時點差佇列（兩根已收盤分鐘 + 一根形成中分鐘）
    m1 = t0 + OFF
    m2 = m1 + 60
    m3 = m2 + 60
    eu_idx = ea.find_symbol_index("EURUSD")
    ea.sample_spread(eu_idx, m1, 12)
    ea.sample_spread(eu_idx, m1, 18)        # m1: last=18, max=18, avg=15.0, n=2
    ea.sample_spread(eu_idx, m2, 20)        # 觸發 m1 入隊；m2 開始採樣
    ea.sample_spread(eu_idx, m2, 24)        # m2: last=24, max=24, avg=22.0, n=2
    ea.sample_spread(eu_idx, m3, 9)         # 觸發 m2 入隊；m3 正在形成中（last=9, n=1）
    assert ea.g_qCnt[eu_idx] == 2
    assert ea.g_formT[eu_idx] == m3 and ea.g_sCnt[eu_idx] == 1 and ea.g_sLast[eu_idx] == 9

    # 歷史 K 線就緒（含 EURUSD、GBPUSD、USDJPY.m）
    ea.add_bar("EURUSD", m1, 1.08510)
    ea.add_bar("EURUSD", m2, 1.08520)
    ea.add_bar("GBPUSD", m1, 1.27010)
    ea.add_bar("GBPUSD", m2, 1.27020)
    ea.add_bar("USDJPY.m", m1, 153.210)
    ea.add_bar("USDJPY.m", m2, 153.220)

    # Step 3：服務端熱啟用 GBPUSD、USDJPY（券商僅有 USDJPY.m）、AUDUSD（券商完全不存在）
    collection.set_symbol(data_dir, "GBPUSD", enabled=True, base_symbol_map=cfg.symbol_map)
    collection.set_symbol(data_dir, "USDJPY", enabled=True, base_symbol_map=cfg.symbol_map)
    collection.set_symbol(data_dir, "AUDUSD", enabled=True, base_symbol_map=cfg.symbol_map)

    # Step 4：推進時鐘觸發下一次 heartbeat（先不送 bars，驗證 sync 過程完全保留 EURUSD 佇列！）
    t_sync = t0 + 130
    clock.t = t_sync
    ea.on_timer(t_sync, send_bars=False)
    assert ea.hb_calls == 2
    # 清單自動重組：保留 EURUSD/XAUUSD，加入 GBPUSD 與後綴補齊後的 USDJPY.m，跳過 AUDUSD
    assert ea.g_sym == ["EURUSD", "XAUUSD", "GBPUSD", "USDJPY.m"]
    assert "skip:AUDUSD" in ea.logs
    assert ea.g_needHello is True

    # 驗證 EURUSD 佇列與形成中採樣 100% 無損保留
    eu_new = ea.find_symbol_index("EURUSD")
    assert ea.g_qCnt[eu_new] == 2
    assert ea.g_formT[eu_new] == m3 and ea.g_sCnt[eu_new] == 1 and ea.g_sLast[eu_new] == 9
    p1 = ea.queue_find(eu_new, m1)
    p2 = ea.queue_find(eu_new, m2)
    assert p1 >= 0 and ea.g_qC[p1] == 18 and ea.g_qMx[p1] == 18 and ea.g_qAvg[p1] == pytest.approx(15.0)
    assert p2 >= 0 and ea.g_qC[p2] == 24 and ea.g_qMx[p2] == 24 and ea.g_qAvg[p2] == pytest.approx(22.0)

    # Step 5：下一秒 OnTimer 觸發恰好一次新 hello，並推送 EURUSD（bf=0 實時點差）、GBPUSD、USDJPY.m 落盤
    clock.t = t_sync + 1
    ea.on_timer(t_sync + 1, send_bars=True)
    assert ea.hello_calls == 2
    assert ea.g_needHello is False

    # 連續多輪 OnTimer 與多次 heartbeat（即使券商缺 AUDUSD），絕不再觸發額外 hello！
    for step in range(1, 5):
        t_next = t_sync + 1 + step * 15
        clock.t = t_next
        ea.on_timer(t_next, send_bars=True)
    assert ea.hello_calls == 2, "券商缺 AUDUSD 不得造成無限 hello 迴圈"
    assert ea.hb_calls >= 6

    # 驗證 Receiver LiveStore 落盤資料：EURUSD 為 bf=0 實時點差無損保留，GBPUSD 與 USDJPY 均落盤
    eu_df = rec.store.read("windows-office", "EURUSD")
    assert len(eu_df) == 2
    assert (~eu_df["backfill"]).all(), "EURUSD 遷移後必須保留 bf=0 實時點差記錄"
    assert list(eu_df["spread_close"]) == [18.0, 24.0]
    assert list(eu_df["spread_max"]) == [18.0, 24.0]
    assert list(eu_df["spread_avg"]) == [15.0, 22.0]
    assert list(eu_df["spread_n"]) == [2, 2]

    gbp_df = rec.store.read("windows-office", "GBPUSD")
    assert len(gbp_df) == 2
    jpy_df = rec.store.read("windows-office", "USDJPY")
    assert len(jpy_df) == 2


def test_index_shift_wrapped_queue_migration_and_fallbacks(tmp_path):
    t0 = int(pd.Timestamp("2026-12-16 10:00", tz="UTC").timestamp())
    clock = Clock(t0)
    data_dir = tmp_path / "data"
    cfg = BridgeConfig(symbol_map={"EURUSD": "EURUSD", "XAUUSD": "XAUUSD"}, history_check=False)
    rec = Receiver(
        cfg,
        BASE_SYMS,
        tmp_path / "live",
        tmp_path / "state.json",
        hist_data_dir=data_dir,
        now=clock,
        workstation="windows-office",
    )

    broker_specs = {"EURUSD": (5, 1.08500), "XAUUSD": (2, 2650.00)}
    # 故意用小佇列 Q=4，讓 XAUUSD（索引 1）發生環形繞回（qHead > 0）
    ea = EaV103Client(rec, broker_specs, inp_symbols="EURUSD,XAUUSD", queue_max=4, heartbeat_sec=10)
    ea.on_timer(t0)
    assert ea.hello_calls == 1

    xau_idx = ea.find_symbol_index("XAUUSD")
    assert xau_idx == 1
    base_t = t0 + OFF
    # 推 6 根進 Q=4 的環形佇列，強制繞回並丟棄最舊 2 根（保留第 2,3,4,5 根，且 qHead != 0）
    for k in range(6):
        ea.sample_spread(xau_idx, base_t + k * 60, 30 + k)
    ea.sample_spread(xau_idx, base_t + 6 * 60, 99)      # 正在形成中的第 6 根
    assert ea.g_qCnt[xau_idx] == 4 and ea.g_qHead[xau_idx] != 0

    # 服務端停用 EURUSD，只剩 XAUUSD → XAUUSD 索引從 1 前移到 0！
    collection.set_symbol(data_dir, "EURUSD", enabled=False)
    clock.t = t0 + 20
    ea.on_timer(t0 + 20, send_bars=False)

    assert ea.g_sym == ["XAUUSD"]
    # 只移除品種、沒新增品種 → 不必多發 hello
    assert ea.hello_calls == 1 and ea.g_needHello is False
    # 確認繞回的 4 筆環形佇列點差與形成中採樣完整保留在索引 0
    assert ea.g_qCnt[0] == 4
    for k in range(2, 6):
        pos = ea.queue_find(0, base_t + k * 60)
        assert pos >= 0 and ea.g_qC[pos] == 30 + k
    assert ea.g_formT[0] == base_t + 6 * 60 and ea.g_sLast[0] == 99

    # 若回應清單所有品種在券商皆不可用 → 保留現有非空清單、不發空 symbols、記下 rev 防死循環
    fake_all_missing = json.dumps(
        {"ok": True, "need": {}, "wanted_symbols": ["NOSUCH1", "NOSUCH2"], "symbols_rev": "deadbeef1234"},
        separators=(",", ":"),
    )
    ea.sync_wanted_symbols(fake_all_missing, False)
    assert ea.g_sym == ["XAUUSD"]
    assert ea.g_symbolsRev == "deadbeef1234"
    assert ea.g_needHello is False

    # 舊版接收端（不含 wanted_symbols / symbols_rev）→ 無副作用
    ea.sync_wanted_symbols('{"ok":true,"need":{}}', False)
    assert ea.g_sym == ["XAUUSD"]

    # InpAutoSyncSymbols=False → 忽略任何服務端變更
    ea_off = EaV103Client(rec, broker_specs, inp_symbols="EURUSD,XAUUSD", inp_auto_sync=False, queue_max=4)
    ea_off.on_timer(t0 + 30)
    assert ea_off.g_sym == ["EURUSD", "XAUUSD"]
    assert ea_off.g_symbolsRev == ""
