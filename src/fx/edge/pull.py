"""`fx edge pull --host <id>`：Mac 端長駐拉取工作站寄件匣。

每筆記錄依序：
  1. 驗結構與 h；seq ≤ 游標 ⟹ 重複，不轉送（若同 seq 的 h 與先前不同 ⟹ 前綴被改寫，告警停拉）。
  2. 驗鏈：seq 必須是游標 + 1 且 prev 等於游標的 h；接不上 ⟹ 寫 alarm.json、停拉、不覆蓋任何東西。
  3. 原樣鏡像到 data/edge/<host>/outbox/（同名分段、寫 → flush → fsync）。
  4. v1 行情請求轉送 Mac 接收端 127.0.0.1:<bridge.port>（帶令牌與 X-FX-Edge-Received-At）。
     2xx ⟹ 前進；5xx／連不上 ⟹ 不前進，斷線退避重連（之後從游標 + 1 重拉）；
     401/403/404/405/411/413/415（設定問題）⟹ 停拉；其他 4xx（內容被拒）⟹ 記 rejected.jsonl 後前進。
     影子帳本記錄（shadow_protocol.KINDS）不轉送、不記 events.jsonl，只計數（由 Mac 影子併帳器從鏡像讀）。
     策略包記錄（PACKAGE_KINDS：package_event、target_book）同樣只鏡像、只計數（由 Mac 策略包匯總從鏡像讀）。
     下單網關記錄（GATEWAY_KINDS，E4）不轉送：gateway_event 追加到 gateway/events.jsonl（按 seq 去重），
     gateway_summary 原子寫成 gateway/accounts/<帳號>.json；當下登入的帳戶另寫 gateway/latest.json。
     其他種類（如 outbox_recovered 事件）不轉送，記 events.jsonl。
  5. 原子更新游標檔 cursor.json（seq + h），再回 ack。
遠端指令固定（cd 工作站根 && python -u -m fx.edge outbox follow --from <整數>），不接受任意參數。
"""
from __future__ import annotations

import http.client
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

from ..bridge import protocol
from ..bridge.httpd import EDGE_HOST_HEADER, RECEIVED_AT_HEADER
from .filelock import FileLock, LockHeld
from .follow import COLLECTION_CAP, MAX_IN, MAX_WIRE, PROTO, wire
from .pull_drill import PullDrill
from .shadow_protocol import KINDS as SHADOW_KINDS
from .outbox import (GENESIS, SEG_RE, ChainBroken, _last_newline, atomic_write_json, check_record, decode_body,
                     encode_line, iso, parse_iso)

STOP_CODES = {401, 403, 404, 405, 411, 413, 415}
PACKAGE_KINDS = ("package_event", "target_book")      # E3：工作站包管理器回傳（fx.shadow.package_mirror 讀鏡像）
GATEWAY_KINDS = ("gateway_event", "gateway_summary")  # E4：工作站下單網關回傳（fx.edge.gateway_host）
SESSION_SILENCE_S = 30.0          # 這麼久沒有任何一行（記錄或心跳）⟹ 當作斷線
BACKOFF_MAX_S = 60.0
RECENT_KEEP = 20000


class PullError(Exception):
    """設定或環境問題：停拉。"""


class ChainAlarm(PullError):
    """鏈接不上或前綴被改寫：告警停拉，不覆蓋。"""


class Transient(Exception):
    """斷線、超時、Mac 接收端暫時不可用：退避後重連。"""


# ── 鏡像 ─────────────────────────────────────────────────
class Mirror:
    """Mac 端的寄件匣原樣副本（同名分段）。開檔時截掉殘行。"""

    def __init__(self, d: Path):
        self.dir = Path(d)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.last_seq, self.last_h, self.last_name = 0, None, None
        names = sorted(n for n in os.listdir(self.dir) if SEG_RE.fullmatch(n))
        for n in reversed(names):
            p = self.dir / n
            with open(p, "r+b") as f:
                size = f.seek(0, os.SEEK_END)
                end = _last_newline(f, size)
                if end != size:
                    f.truncate(end)
                    f.flush()
                    os.fsync(f.fileno())
                if end == 0:
                    continue
                start = _last_newline(f, end - 1)
                f.seek(start)
                rec = json.loads(f.read(end - start))
                self.last_seq, self.last_h, self.last_name = int(rec["seq"]), rec["h"], n
                break

    def append(self, rec: dict):
        if rec["seq"] <= self.last_seq:
            if rec["seq"] == self.last_seq and rec["h"] != self.last_h:
                raise ChainAlarm(f"鏡像裡 seq {rec['seq']} 的 h 與這次收到的不同")
            return                                   # 上次已鏡像（崩潰在轉送前）
        name = "outbox-" + time.strftime("%Y%m%d", time.gmtime(parse_iso(rec["at"]))) + ".jsonl"
        if self.last_name and name < self.last_name:
            name = self.last_name
        with open(self.dir / name, "ab") as f:
            f.write(encode_line(rec))
            f.flush()
            os.fsync(f.fileno())
        self.last_seq, self.last_h, self.last_name = rec["seq"], rec["h"], name


# ── 轉送 ─────────────────────────────────────────────────
def make_forwarder(port: int, token: str | None, *, host: str = "127.0.0.1", timeout: float = 15.0,
                   now=time.time, edge_host: str | None = None):
    """回傳 forward(path, body, received_at_epoch) → (狀態碼, 回應體)；連不上 ⟹ Transient。"""
    def forward(path: str, body: bytes, received_at: float):
        headers = {"Content-Type": "application/json",
                   RECEIVED_AT_HEADER: iso(min(received_at, now()))}
        if token:
            headers[protocol.TOKEN_HEADER] = token
        if edge_host:
            headers[EDGE_HOST_HEADER] = edge_host
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            c.request("POST", path, body=body, headers=headers)
            r = c.getresponse()
            return int(r.status), r.read(64 * 1024)
        except (OSError, http.client.HTTPException) as e:
            raise Transient(f"Mac 接收端連不上：{type(e).__name__}") from None
        finally:
            c.close()
    return forward


# ── 會話（stdout 行 / stdin 行）─────────────────────────
class Session:
    """包一對二進位串流：讀者執行緒把行放進佇列（不依賴 select，Windows/macOS 都可用）。"""

    def __init__(self, rfile, wfile, closer=None):
        self.rfile, self.wfile, self.closer = rfile, wfile, closer
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, name="edge-pull-reader", daemon=True).start()

    def _read(self):
        try:
            while True:
                line = self.rfile.readline(MAX_WIRE + 1)
                if not line:
                    break
                self.q.put(line)
        except (OSError, ValueError) as e:
            self.q.put(e)
        finally:
            self.q.put(None)

    def recv(self, timeout: float) -> dict:
        try:
            item = self.q.get(timeout=timeout)
        except queue.Empty:
            raise Transient(f"{timeout:.0f} 秒沒有收到工作站的任何一行") from None
        if item is None:
            raise Transient("工作站連線已關閉")
        if isinstance(item, Exception):
            raise Transient(f"讀取失敗：{item}")
        if len(item) > MAX_WIRE or not item.endswith(b"\n"):
            raise Transient("工作站送來的行過長或不完整")
        try:
            msg = json.loads(item)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise Transient("工作站送來的不是 JSON") from None
        if not isinstance(msg, dict) or msg.get("v") != PROTO:
            raise Transient("工作站協議版本不符")
        return msg

    def ack(self, seq: int):
        try:
            self.wfile.write(wire({"type": "ack", "v": PROTO, "seq": int(seq)}))
            self.wfile.flush()
        except (OSError, ValueError) as e:
            raise Transient(f"回 ack 失敗：{type(e).__name__}") from None

    def send_collection(self, payload: dict):
        try:
            self.wfile.write(wire({"type": "collection", "v": PROTO, "payload": payload}, limit=MAX_IN))
            self.wfile.flush()
        except (OSError, ValueError) as e:
            raise Transient(f"同步採集設定失敗：{type(e).__name__}") from None

    def close(self):
        for f in (self.wfile,):
            try:
                f.close()
            except OSError:
                pass
        if self.closer:
            self.closer()


def build_follow_command(host, remote_root: str, from_seq: int) -> list[str]:
    """固定的遠端指令：只有 --from 的整數是變的。"""
    from ..shadow.hosts import _remote_arg
    if type(from_seq) is not int or from_seq < 1:
        raise ValueError("from_seq 必須是 ≥ 1 的整數")
    root = _remote_arg(host.home_path(remote_root).replace("/", "\\"))
    python = _remote_arg(host.python)
    remote = f"cd /d {root} && {python} -u -m fx.edge outbox follow --from {from_seq}"
    base = host._base_command(batch=True)
    return [*base[:-1], "-o", "ServerAliveCountMax=3", host.destination, remote]


def ssh_transport(host, remote_root: str):
    def open_session(from_seq: int) -> Session:
        argv = build_follow_command(host, remote_root, from_seq)
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None, bufsize=0)

        def closer():
            if child.poll() is None:
                try:
                    child.terminate()
                    child.wait(timeout=5)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        child.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        child.wait(timeout=5)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass
            for f in (child.stdout,):
                try:
                    f.close()
                except OSError:
                    pass
        return Session(child.stdout, child.stdin, closer)
    return open_session


def _last_seq(path: Path) -> int:
    """jsonl 最後一行的 seq（沒有檔或讀不懂 ⟹ 0）。"""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - (1 << 16)))
            lines = [x for x in f.read().split(b"\n") if x.strip()]
        seq = json.loads(lines[-1]).get("seq") if lines else 0
    except (OSError, ValueError):
        return 0
    return seq if type(seq) is int else 0


# ── 拉取者 ───────────────────────────────────────────────
class Puller:
    def __init__(self, host_id: str, data_dir: Path, forward, *, now=time.time,
                 collection_path: Path | None = None):
        self.host_id = host_id
        self.dir = Path(data_dir) / host_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.forward = forward
        self.receiver = None
        self.now = now
        self.collection_path = Path(collection_path) if collection_path is not None else None
        self._lock = FileLock(self.dir / ".pull.lock")
        try:
            self._lock.acquire(note=str(os.getpid()))
        except LockHeld:
            raise PullError(f"{host_id} 已有另一個 pull 在跑") from None
        self.cursor = self._load_cursor()
        self.mirror = Mirror(self.dir / "outbox")
        self.drill = PullDrill(self.dir, now)
        self.recent: OrderedDict[int, str] = OrderedDict()
        if self.cursor["seq"]:
            self.recent[self.cursor["seq"]] = self.cursor["h"]
        self.stats = {"forwarded": 0, "duplicates": 0, "rejected": 0, "events": 0, "sessions": 0,
                      "shadow": 0, "packages": 0, "gateway": 0}
        self.status = {"state": "starting", "remote_last_seq": None, "last_contact": None, "last_error": None}
        self._last_status = 0.0

    # 檔案
    @property
    def cursor_path(self) -> Path:
        return self.dir / "cursor.json"

    @property
    def alarm_path(self) -> Path:
        return self.dir / "alarm.json"

    def _load_cursor(self) -> dict:
        p = self.dir / "cursor.json"
        if not p.exists():
            return {"seq": 0, "h": GENESIS}
        try:
            c = json.loads(p.read_text(encoding="utf-8"))
            if type(c.get("seq")) is not int or c["seq"] < 0 or not isinstance(c.get("h"), str) or len(c["h"]) != 64:
                raise ValueError
            return c
        except (OSError, ValueError):
            raise PullError(f"游標檔 {p} 讀不懂；請人工核對後再拉") from None

    def _append_jsonl(self, name: str, obj: dict):
        with open(self.dir / name, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _gateway_record(self, rec):
        """E4 下單網關回傳：讀不懂只計數告警（記 events.jsonl），不停拉。"""
        try:
            body = json.loads(decode_body(rec).decode("utf-8"))
            if not isinstance(body, dict) or type(body.get("login")) is not int:
                raise ValueError("缺帳號")
        except (ValueError, UnicodeDecodeError) as e:
            self._append_jsonl("events.jsonl", {"seq": rec["seq"], "at": rec["at"], "kind": rec["kind"],
                                                "error": f"讀不懂：{e}"[:200]})
            return
        gdir = self.dir / "gateway"
        if rec["kind"] == "gateway_event":
            path = gdir / "events.jsonl"
            if rec["seq"] <= _last_seq(path):
                return                                   # 崩潰後重拉：已記過
            gdir.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"seq": rec["seq"], "received_at": rec["at"], **body}, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return
        (gdir / "accounts").mkdir(parents=True, exist_ok=True)
        atomic_write_json(gdir / "accounts" / f"{body['login']}.json", {**body, "seq": rec["seq"]})
        if body.get("current"):
            atomic_write_json(gdir / "latest.json", {**body, "seq": rec["seq"]})

    def write_status(self, force: bool = False):
        t = self.now()
        if not force and t - self._last_status < 1.0:
            return
        self._last_status = t
        atomic_write_json(self.dir / "pull_status.json", {
            "host": self.host_id, "outage_drill_version": 1, **self.status, "cursor_seq": self.cursor["seq"],
            "cursor_at": self.cursor.get("at"), **self.stats, "updated_at": iso(t)})

    def alarm(self, reason: str, rec: dict | None = None):
        body = {"at": iso(self.now()), "reason": reason, "cursor_seq": self.cursor["seq"],
                "cursor_h": self.cursor["h"]}
        if rec is not None:
            body["record"] = {k: rec.get(k) for k in ("seq", "at", "kind", "prev", "h")}
        if not self.alarm_path.exists():                 # 不覆蓋最早的那次告警
            atomic_write_json(self.alarm_path, body)
        self.status.update(state="alarm", last_error=reason)
        self.write_status(force=True)

    # 每筆記錄
    def handle(self, rec) -> bool:
        """處理一筆記錄；回傳 True = 游標前進了。"""
        try:
            check_record(rec)
        except ChainBroken as e:
            raise ChainAlarm(f"收到的記錄不合法：{e}") from None
        seq = rec["seq"]
        if seq <= self.cursor["seq"]:
            known = self.recent.get(seq)
            if known is not None and known != rec["h"]:
                raise ChainAlarm(f"seq {seq} 的 h 與先前拉到的不同（工作站寄件匣前綴被改寫？）")
            self.stats["duplicates"] += 1
            return False
        if seq != self.cursor["seq"] + 1 or rec["prev"] != self.cursor["h"]:
            raise ChainAlarm(f"鏈接不上：游標在 seq {self.cursor['seq']}，收到 seq {seq}"
                             + ("" if seq != self.cursor["seq"] + 1 else "（prev 不符）"))
        self.mirror.append(rec)
        kind, path = rec["kind"], rec["path"]
        if protocol.PATHS.get(path) == kind:
            status, payload = self.forward(path, decode_body(rec), parse_iso(rec["at"]))
            if 200 <= status < 300:
                self.stats["forwarded"] += 1
            elif status in STOP_CODES:
                raise PullError(f"Mac 接收端拒收 seq {seq}（HTTP {status}）：設定問題，停拉")
            elif 400 <= status < 500:
                self.stats["rejected"] += 1
                self._append_jsonl("rejected.jsonl", {"at": iso(self.now()), "seq": seq, "status": status,
                                                      "kind": kind, "reply": payload[:500].decode("utf-8", "replace")})
            else:
                raise Transient(f"Mac 接收端暫時不可用（HTTP {status}）")
        elif kind in SHADOW_KINDS:
            self.stats["shadow"] += 1
        elif kind in PACKAGE_KINDS:
            self.stats["packages"] += 1
        elif kind in GATEWAY_KINDS:
            self.stats["gateway"] += 1
            self._gateway_record(rec)
        else:
            self.stats["events"] += 1
            self._append_jsonl("events.jsonl", {"seq": seq, "at": rec["at"], "kind": kind,
                                                "body": decode_body(rec).decode("utf-8", "replace")[:2000]})
        self.cursor = {"seq": seq, "h": rec["h"], "at": rec["at"], "kind": kind, "updated_at": iso(self.now())}
        atomic_write_json(self.cursor_path, self.cursor)
        self.recent[seq] = rec["h"]
        while len(self.recent) > RECENT_KEEP:
            self.recent.popitem(last=False)
        return True

    def _market_status(self, msg):
        status = msg.get("market")
        if self.receiver is not None:
            self.status["assisted"] = self.receiver.observe(status)
        if status in ("listening", "mt4_stopped", "receiver_stopped", "unknown"):
            self.status.update(market=status, market_at=iso(self.now()))
        else:
            self.status.pop("market", None)
            self.status.pop("market_at", None)

    def _sync_collection_if_needed(self, sess: Session, sent_sig):
        if self.collection_path is None:
            return sent_sig
        from ..bridge import collection
        sig = collection.stat_sig(self.collection_path)
        if sig is None or sig == sent_sig:
            return sent_sig
        try:
            payload = collection.load_payload(self.collection_path)
        except (OSError, ValueError):
            return sent_sig
        sess.send_collection(payload)
        return sig

    def run_session(self, sess: Session, *, silence_s: float = SESSION_SILENCE_S,
                    stop: threading.Event | None = None) -> int:
        """跑一個會話直到斷線（Transient）或停止；回傳本會話前進了幾筆。"""
        stop = stop or threading.Event()
        n = 0
        self.stats["sessions"] += 1
        try:
            hello = sess.recv(silence_s)
            if hello.get("type") == "error":
                raise Transient(f"工作站回報錯誤：{hello.get('error')}")
            if hello.get("type") != "hello" or hello.get("from") != self.cursor["seq"] + 1:
                raise Transient("工作站握手不符")
            raw_caps = hello.get("caps")
            supports_collection = isinstance(raw_caps, list) and COLLECTION_CAP in raw_caps
            sent_col_sig = None
            self._remote_last(hello.get("last_seq"))
            self._market_status(hello)
            self.drill.connected(self.status["remote_last_seq"], self.cursor)
            self.status.update(state="connected", last_contact=iso(self.now()), last_error=None)
            self.write_status(force=True)
            if supports_collection:
                sent_col_sig = self._sync_collection_if_needed(sess, sent_col_sig)
            while not stop.is_set() and not self.drill.pausing():
                msg = sess.recv(silence_s)
                t = msg.get("type")
                self.status["last_contact"] = iso(self.now())
                if t == "rec":
                    if self.handle(msg.get("rec")):
                        n += 1
                        self.drill.advanced(self.cursor)
                        sess.ack(self.cursor["seq"])
                    if supports_collection:
                        sent_col_sig = self._sync_collection_if_needed(sess, sent_col_sig)
                elif t == "hb":
                    self._remote_last(msg.get("last_seq"))
                    self._market_status(msg)
                    sess.ack(self.cursor["seq"])
                    if supports_collection:
                        sent_col_sig = self._sync_collection_if_needed(sess, sent_col_sig)
                elif t == "error":
                    raise Transient(f"工作站回報錯誤：{msg.get('error')}")
                else:
                    raise Transient(f"不認得的訊息類型 {t!r}")
                self.write_status()
            return n
        finally:
            sess.close()

    def _remote_last(self, last):
        if type(last) is not int or last < 0:
            raise Transient("工作站回報的 last_seq 不對")
        self.status["remote_last_seq"] = last
        if last < self.cursor["seq"]:
            raise ChainAlarm(f"工作站寄件匣只到 seq {last}，比 Mac 已拉到的 {self.cursor['seq']} 少（被截尾？）")

    def run_forever(self, open_session, *, stop: threading.Event | None = None, sleep=None,
                    silence_s: float = SESSION_SILENCE_S, max_sessions: int | None = None) -> int:
        """長駐：斷線指數退避重連。回傳碼：0 被要求停止，2 鏈告警，3 設定問題。"""
        stop = stop or threading.Event()
        sleep = sleep or stop.wait
        if self.alarm_path.exists():
            sys.stderr.write(f"{self.alarm_path} 存在（先前告警停拉）；人工核對後刪除它再拉。\n")
            return 2
        backoff, sessions = 1.0, 0
        try:
            while not stop.is_set():
                if self.drill.pausing() and self.drill.paused(self.cursor, self.mirror):
                    if self.status.get("state") != "drill_paused":
                        self.status.update(state="drill_paused", last_error=None)
                        self.write_status(force=True)
                    sleep(1.0)
                    continue
                if max_sessions is not None and sessions >= max_sessions:
                    return 0
                sessions += 1
                started = time.monotonic()
                try:
                    sess = open_session(self.cursor["seq"] + 1)
                    n = self.run_session(sess, silence_s=silence_s, stop=stop)
                    if stop.is_set():
                        return 0
                except ChainAlarm as e:
                    self.alarm(str(e))
                    return 2
                except PullError as e:
                    self.status.update(state="stopped", last_error=str(e))
                    self.write_status(force=True)
                    return 3
                except (Transient, OSError) as e:
                    self.status.update(state="backoff", last_error=str(e))
                    self.write_status(force=True)
                    n = 0
                if self.drill.pausing():
                    continue
                if n or time.monotonic() - started > 60:
                    backoff = 1.0
                sleep(backoff)
                backoff = min(BACKOFF_MAX_S, backoff * 2)
            return 0
        finally:
            if self.status.get("state") not in ("alarm", "stopped"):
                self.status["state"] = "stopped"
            self.write_status(force=True)

    def close(self):
        try:
            if self.receiver is not None:
                self.receiver.close()
        finally:
            self._lock.release()


def main(host_id: str, *, max_sessions: int | None = None) -> int:
    """CLI 入口：讀設定、建 SSH 傳輸與 Mac 接收端轉送，長駐拉取。"""
    import signal

    from ..bridge.collection import mac_collection_path
    from ..bridge.httpd import ConfigError, load_token
    from ..data import config
    from ..shadow.hosts import load_hosts
    from .settings import merged_settings
    st = merged_settings()
    hosts = load_hosts(st)
    host = hosts.get(host_id)
    if host is None or not host.enabled:
        sys.stderr.write(f"沒有啟用的工作站 {host_id}（settings 的 shadow.workers）\n")
        return 3
    pst = ((st.get("edge") or {}).get("pull") or {})
    hcfg = (pst.get("hosts") or {}).get(host_id) or {}
    remote_root = hcfg.get("remote_root") or host.remote_root
    d = Path(os.environ.get("FX_EDGE_PULL_DIR") or pst.get("data_dir") or "data/edge")
    d = d if d.is_absolute() else config.ROOT / d
    bst = st.get("bridge") or {}
    try:
        token = load_token(bst, config.ROOT)
    except ConfigError as e:
        sys.stderr.write(f"讀不到接收端令牌：{e}\n")
        return 3
    fwd = make_forwarder(int(bst.get("port", 8790)), token, edge_host=host_id)
    try:
        p = Puller(host_id, d, fwd)
    except PullError as e:
        sys.stderr.write(f"{e}\n")
        return 3
    p.collection_path = mac_collection_path(config.data_dir())
    stop = threading.Event()

    def _term(*_):
        stop.set()
    for sig in ("SIGTERM", "SIGINT"):
        signal.signal(getattr(signal, sig), _term)
    try:
        if host_id == "windows-mt4" and hcfg.get("market_only") is True and hcfg.get("assist_receiver") is True:
            from .home import HomeReceiver
            p.receiver = HomeReceiver(host, remote_root)
        print(f"開始拉取 {host_id}：游標 seq {p.cursor['seq']}；資料在 {p.dir}", flush=True)
        return p.run_forever(ssh_transport(host, remote_root), stop=stop, max_sessions=max_sessions)
    finally:
        p.close()
