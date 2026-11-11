"""模擬 EA：按與 mt4/FxBridgeEA.mq4 相同的協議和工作方式向接收端發數據，給測試和演示用。

工作方式與 EA 一一對應（見 docs/橋接協議.md「EA 的工作方式」）：
- 啟動和每次重連先發 hello，按回應的 need 定每個品種的游標（下一根要發的服務器時間）；
- 每個定時步：採樣點差；把游標之後、已收盤的根按批發出（有分鐘內點差記錄的是實時根，否則是補發根）；
- 發送失敗退避重試，實時點差記錄排隊，隊列滿了丟最舊的（那幾根之後按補發根發）；
- 定時發心跳；任何回應裡的 need 都可以把游標往回撥。

數據：從歷史檔案取一段 M1，按整週平移到「現在」附近重放（保留星期幾和鐘點，週末休市照樣休市）。
**只讀 2023 年及以前的數據**：平移後映射回去的歷史時間一旦到 2024 年就拒絕運行。
虛擬時鐘從「現在 − 時長」走到「現在」：加速時所有根都在過去，不會出現未來的根。
"""
from __future__ import annotations

import json
import math
import random
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import protocol

HIST_LIMIT = pd.Timestamp("2024-01-01", tz="UTC")       # 模擬器不讀這之後的歷史數據
EA_VERSION = "sim-1.0"


@dataclass
class SimSymbol:
    broker: str
    system: str
    digits: int
    bars: pd.DataFrame                  # time（平移後的 UTC）、bid_*/ask_*、volume；已按 digits 取整


@dataclass
class Faults:
    disconnect: list = field(default_factory=list)     # [(虛擬 UTC 秒起, 止)]：期間網絡不通
    shuffle: float = 0.0                # 相鄰兩個實時包交換順序的概率
    dup: float = 0.0                    # 一個包重發一次的概率
    bad: float = 0.0                    # 插一個壞包的概率
    seed: int = 0


class Transport:
    """真的 HTTP（urllib）。測試也走這個，接收端綁 127.0.0.1 的臨時端口。"""

    def __init__(self, url: str, token: str | None, timeout: float = 5.0):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def post(self, path: str, body: bytes) -> tuple[int, dict | None]:
        req = urllib.request.Request(self.url + path, data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              **({protocol.TOKEN_HEADER: self.token} if self.token else {})})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            except ValueError:
                return e.code, None
        except (urllib.error.URLError, OSError, TimeoutError):
            return -1, None


class SimEA:
    def __init__(self, transport: Transport, symbols: list[SimSymbol], *, server="Sim-Broker-Demo", company="Sim Broker Ltd",
                 offset_s: int = 7200, offset_switch: tuple[int, int] | None = None, pc_skew_s: int = 0,
                 backfill_days: int = 7, batch: int = 300, queue_max: int = 1440, heartbeat_s: int = 10,
                 step_s: int = 10, faults: Faults | None = None, log=None):
        self.tr = transport
        self.syms = symbols
        self.server, self.company = server, company
        self.offset_s, self.offset_switch, self.pc_skew_s = offset_s, offset_switch, pc_skew_s
        self.backfill_days, self.batch, self.queue_max = backfill_days, batch, queue_max
        self.heartbeat_s, self.step_s = heartbeat_s, step_s
        self.faults = faults or Faults()
        self.rng = random.Random(self.faults.seed)
        self.log = log or (lambda s: None)
        self.v = 0                                  # 虛擬 UTC 秒
        self.need_hello = True
        self.backoff_until = 0
        self.backoff = 1
        self.last_hb = -10**9
        self.cursor = {s.broker: None for s in symbols}
        self.queue = {s.broker: deque() for s in symbols}         # 實時點差記錄：{t_server: sp}
        self.qtimes = {s.broker: {} for s in symbols}
        self.seen_forming = {s.broker: None for s in symbols}
        self.dropped = 0
        self.held = None                            # 亂序：扣住的一個包
        self.stats = {"hello": 0, "bars_packets": 0, "heartbeats": 0, "failed": 0, "rejected": 0,
                      "live_sent": 0, "backfill_sent": 0, "dup": 0, "bad": 0, "shuffled": 0, "need_rewinds": 0}
        self._idx = {s.broker: ((pd.to_datetime(s.bars["time"], utc=True) - pd.Timestamp(0, tz="UTC"))
                                 // pd.Timedelta(seconds=1)).to_numpy(dtype=np.int64) for s in symbols}

    # ── 時間 ─────────────────────────────────────────────
    def off_at(self, utc: int) -> int:
        if self.offset_switch and utc >= self.offset_switch[0]:
            return self.offset_switch[1]
        return self.offset_s

    def times(self) -> dict:
        last = self._last_tick_utc()
        return {"server": int(last + self.off_at(last)), "gmt": int(self.v + self.pc_skew_s),
                "local": int(self.v + self.pc_skew_s + 8 * 3600)}

    def _last_tick_utc(self) -> int:
        """TimeCurrent：最近一筆報價的時刻。兩分鐘內有 K 線就當作現在，否則停在最後一根的收盤。"""
        best = None
        for s in self.syms:
            ts = self._idx[s.broker]
            i = np.searchsorted(ts, self.v - 59, side="right") - 1      # 開盤 ≤ v−59 ⟹ 已經有報價
            if i >= 0:
                best = max(best or 0, int(ts[i]) + 59)
        if best is None:
            return self.v
        return self.v if self.v - best < 120 else best

    # ── 封包 ─────────────────────────────────────────────
    def envelope(self) -> dict:
        return {"proto": protocol.PROTO_VERSION, "ea": EA_VERSION,
                "source": {"server": self.server, "company": self.company}, "times": self.times()}

    def _post(self, path: str, obj: dict) -> tuple[int, dict | None]:
        if any(a <= self.v < b for a, b in self.faults.disconnect):
            return -1, None
        return self.tr.post(path, json.dumps(obj, separators=(",", ":")).encode("utf-8"))

    def _fail(self):
        self.stats["failed"] += 1
        self.need_hello = True
        self.backoff_until = self.v + self.backoff
        self.backoff = min(60, self.backoff * 2)

    def _ok(self):
        self.backoff = 1

    def _apply_need(self, resp: dict | None):
        for brk, n in ((resp or {}).get("need") or {}).items():
            if brk in self.cursor and isinstance(n, int) and n > 0:
                lim = self._limit_server()
                n = max(n, lim)
                if self.cursor[brk] is None or n < self.cursor[brk]:
                    self.cursor[brk] = n
                    self.stats["need_rewinds"] += 1

    def _limit_server(self) -> int:
        t = self.times()["server"]
        return t - self.backfill_days * 86400

    def hello(self) -> bool:
        obj = {**self.envelope(), "symbols": [{"sym": s.broker, "digits": s.digits, "point": 10.0 ** -s.digits}
                                              for s in self.syms], "backfill_days": self.backfill_days}
        st, resp = self._post("/bridge/v1/hello", obj)
        self.stats["hello"] += 1
        if st != 200:
            self._fail()
            return False
        lim = self._limit_server()
        for s in self.syms:
            n = (resp.get("need") or {}).get(s.broker)
            if n is None:                    # 被拒（未映射）：不發這個品種
                self.cursor[s.broker] = None
                continue
            self.cursor[s.broker] = max(lim, n) if n else lim
        self.need_hello = False
        self._ok()
        self.log(f"hello 成功：{resp.get('need')} 拒絕 {resp.get('reject')}")
        return True

    # ── 點差採樣（EA 每秒採一次；這裡用歷史根的買賣價差合成）─────────
    def _sample(self):
        for s in self.syms:
            ts = self._idx[s.broker]
            forming = int(self.v // 60 * 60)
            prev = self.seen_forming[s.broker]
            self.seen_forming[s.broker] = forming
            if prev is None or forming == prev:
                continue
            # 這一步跨過了若干個分鐘邊界：其間收盤的根（EA 在線時）都記一條實時點差
            lo, hi = np.searchsorted(ts, prev), np.searchsorted(ts, forming)
            for i in range(lo, hi):
                r = s.bars.iloc[i]
                pt = 10.0 ** -s.digits
                sp = [max(0, int(round((r[f"ask_{f}"] - r[f"bid_{f}"]) / pt))) for f in ("open", "high", "low", "close")]
                t_srv = int(ts[i]) + self.off_at(int(ts[i]) + 60)
                # off 原值 = TimeCurrent − TimeGMT（電腦時鐘偏了，原值跟著偏）
                rec = {"c": sp[3], "max": max(sp), "avg": round(sum(sp) / 4, 2), "n": 60,
                       "off": self.off_at(int(ts[i]) + 60) - self.pc_skew_s}
                q = self.queue[s.broker]
                if len(q) >= self.queue_max:
                    old = q.popleft()
                    self.qtimes[s.broker].pop(old, None)
                    self.dropped += 1
                q.append(t_srv)
                self.qtimes[s.broker][t_srv] = rec

    # ── 發 K 線 ──────────────────────────────────────────
    def _closed_bars(self, s: SimSymbol, cur: int):
        ts = self._idx[s.broker]
        forming_utc = int(self.v // 60 * 60)
        # 服務器時間 ≥ cur 的根：按各根自己的時差換回 UTC 不方便，逐根比較
        out = []
        lo = max(0, np.searchsorted(ts, cur - 16 * 3600))
        for i in range(lo, len(ts)):
            u = int(ts[i])
            if u >= forming_utc:
                break
            t_srv = u + self.off_at(u + 60)
            if t_srv >= cur:
                out.append((i, t_srv))
                if len(out) >= self.batch:
                    break
        return out

    def _bars_packet(self, s: SimSymbol, cur: int, items) -> dict:
        bars = []
        for i, t_srv in items:
            r = s.bars.iloc[i]
            b = {"t": t_srv}
            for k, f in (("o", "open"), ("h", "high"), ("l", "low"), ("c", "close")):
                b[k] = round(float(r[f"bid_{f}"]), s.digits)
            b["v"] = int(r["volume"])
            rec = self.qtimes[s.broker].get(t_srv)
            if rec:
                b["bf"] = 0
                b["off"] = rec["off"]
                b["sp"] = {"c": rec["c"], "max": rec["max"], "avg": rec["avg"], "n": rec["n"]}
            else:
                b["bf"] = 1
            bars.append(b)
        last = s.bars.iloc[items[-1][0]]
        pt = 10.0 ** -s.digits
        spread_now = max(0, int(round((last["ask_close"] - last["bid_close"]) / pt)))
        return {**self.envelope(), "sym": s.broker, "digits": s.digits, "point": pt, "spread_now": spread_now,
                "range": {"from": cur, "to": bars[-1]["t"]}, "bars": bars}

    def _send_bars(self, s: SimSymbol) -> bool:
        cur = self.cursor[s.broker]
        if cur is None:
            return True
        cur = max(cur, self._limit_server())
        items = self._closed_bars(s, cur)
        if not items:
            return True
        pkt = self._bars_packet(s, cur, items)
        if self.faults.bad and self.rng.random() < self.faults.bad:
            self._send_bad(pkt)
        # 亂序：單根實時包按一定概率先扣住，等下一個包發完再發
        single_live = len(pkt["bars"]) == 1 and pkt["bars"][0]["bf"] == 0
        if single_live and self.held is None and self.faults.shuffle and self.rng.random() < self.faults.shuffle:
            self.held = pkt
            self.stats["shuffled"] += 1
            self.cursor[s.broker] = items[-1][1] + 60          # 扣住的包之後再發；游標先走
            return True
        st, resp = self._post("/bridge/v1/bars", pkt)
        self.stats["bars_packets"] += 1
        if st == -1 or st in (401, 403, 429) or st >= 500:
            self._fail()
            return False
        self._ok()
        if st == 200:
            nl = sum(1 for b in pkt["bars"] if b["bf"] == 0)
            self.stats["live_sent"] += nl
            self.stats["backfill_sent"] += len(pkt["bars"]) - nl
        else:                                       # 其他 4xx：這包不合格，跳過（缺口由接收端之後再要）
            self.stats["rejected"] += 1
            self.log(f"bars 被拒 {st}：{(resp or {}).get('error')}")
        last_t = items[-1][1]
        self.cursor[s.broker] = last_t + 60
        for t in [t for t in self.qtimes[s.broker] if t <= last_t]:
            self.qtimes[s.broker].pop(t, None)
        self.queue[s.broker] = deque(t for t in self.queue[s.broker] if t > last_t)
        if self.faults.dup and self.rng.random() < self.faults.dup:
            self.stats["dup"] += 1
            self._post("/bridge/v1/bars", pkt)
        if self.held is not None and self.held is not pkt:
            h, self.held = self.held, None
            self._post("/bridge/v1/bars", h)
        self._apply_need(resp)
        return True

    def _send_bad(self, pkt: dict):
        self.stats["bad"] += 1
        kind = self.rng.randrange(5)
        if kind == 0:
            body = b'{"proto":1,"ea":"x",'                  # 截斷的 JSON
        else:
            bad = json.loads(json.dumps(pkt))
            if kind == 1:
                bad["bars"][0]["h"] = bad["bars"][0]["l"] / 2        # OHLC 不自洽
            elif kind == 2:
                bad["extra_field"] = 1                                # 協議外字段
            elif kind == 3:
                bad["bars"].append(dict(bad["bars"][0]))             # 時間不遞增
            else:
                bad["proto"] = 99
            body = json.dumps(bad).encode("utf-8")
        if not any(a <= self.v < b for a, b in self.faults.disconnect):
            self.tr.post("/bridge/v1/bars", body)

    def heartbeat(self):
        syms = []
        last = self._last_tick_utc()
        for s in self.syms:
            ts = self._idx[s.broker]
            i = np.searchsorted(ts, self.v - 59, side="right") - 1
            if i < 0:
                continue
            r = s.bars.iloc[i]
            pt = 10.0 ** -s.digits
            syms.append({"sym": s.broker, "tick": int(min(last, int(ts[i]) + 59) + self.off_at(int(ts[i]) + 60)),
                         "bid": round(float(r["bid_close"]), s.digits),
                         "spread": max(0, int(round((r["ask_close"] - r["bid_close"]) / pt)))})
        obj = {**self.envelope(), "connected": True, "queue": sum(len(q) for q in self.queue.values()),
               "dropped": self.dropped, "symbols": syms}
        st, resp = self._post("/bridge/v1/heartbeat", obj)
        self.stats["heartbeats"] += 1
        if st != 200:
            self._fail()
            return
        self._apply_need(resp)

    # ── 主循環 ───────────────────────────────────────────
    def step(self):
        self._sample()
        if self.v < self.backoff_until:
            return
        if self.need_hello and not self.hello():
            return
        for s in self.syms:
            for _ in range(20):                    # 一步最多發 20 批（防止長時間卡在補發）
                before = self.cursor[s.broker]
                if not self._send_bars(s) or self.cursor[s.broker] == before:
                    break
        if self.v - self.last_hb >= self.heartbeat_s:
            self.last_hb = self.v
            self.heartbeat()

    def run(self, v_start: int, v_end: int, *, speed: float = 0.0, tail_until: int | None = None, wall=time):
        """虛擬時鐘從 v_start 走到 v_end（加速 speed 倍；0 = 不等待），之後按真實時間走到 tail_until。"""
        self.v = v_start
        t0 = wall.time()
        while self.v <= v_end:
            self.step()
            self.v += self.step_s
            if speed > 0:
                target = t0 + (self.v - v_start) / speed
                d = target - wall.time()
                if d > 0:
                    wall.sleep(d)
        if tail_until:
            while True:
                self.v = int(wall.time())
                if self.v > tail_until:
                    break
                self.step()
                wall.sleep(self.step_s if self.step_s < 5 else 5)
        # 收尾：把扣住的包發掉
        if self.held is not None:
            h, self.held = self.held, None
            self._post("/bridge/v1/bars", h)
        return self.stats


# ── 從歷史檔案取數 ────────────────────────────────────────
def week_shift(now_utc: pd.Timestamp, hours: float, weeks_back: int | None = None) -> int:
    """平移整週數：讓 [now − hours − 回補天數, now] 映射回去的歷史時間全部早於 2024 年。"""
    if weeks_back is None:
        weeks_back = int(math.ceil((now_utc - HIST_LIMIT).total_seconds() / (7 * 86400))) + 1
    return weeks_back


def load_history(data_dir, symbol: str, hist_start: pd.Timestamp, hist_end: pd.Timestamp) -> pd.DataFrame:
    """讀歷史 M1 的 [hist_start, hist_end)；只許 2023 年及以前。"""
    from ..data import store
    if hist_end > HIST_LIMIT:
        raise ValueError(f"模擬器只讀 2023 年及以前的歷史數據，這次要讀到 {hist_end}")
    years = [y for y in range(hist_start.year, hist_end.year + 1) if y <= 2023]
    df = store.read_m1(data_dir, symbol, years=years)
    if df.empty:
        return df
    t = pd.to_datetime(df["time"], utc=True)
    return df[(t >= hist_start) & (t < hist_end)].reset_index(drop=True)


def prepare(df: pd.DataFrame, shift_s: int, digits: int) -> pd.DataFrame:
    out = df.copy()
    out["time"] = pd.to_datetime(out["time"], utc=True) + pd.Timedelta(seconds=shift_s)
    for c in [c for c in out.columns if c.startswith(("bid_", "ask_"))]:
        out[c] = out[c].astype(float).round(digits)
    out["bid_high"] = out[[f"bid_{x}" for x in ("open", "high", "low", "close")]].max(axis=1)
    out["ask_high"] = out[[f"ask_{x}" for x in ("open", "high", "low", "close")]].max(axis=1)
    out["bid_low"] = out[[f"bid_{x}" for x in ("open", "high", "low", "close")]].min(axis=1)
    out["ask_low"] = out[[f"ask_{x}" for x in ("open", "high", "low", "close")]].min(axis=1)
    if "volume" not in out:
        out["volume"] = 1
    out["volume"] = out["volume"].fillna(0).round().clip(lower=0).astype(int)
    return out.sort_values("time").reset_index(drop=True)
