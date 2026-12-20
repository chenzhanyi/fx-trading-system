"""`fx edge outbox follow --from N`：把寄件匣串流到 stdout，從 stdin 收確認。經 SSH 給 Mac 的 pull 用。

協議（版本 1；每行一個 JSON，UTF-8/ASCII，以 \\n 結尾）
  工作站 → Mac（stdout），單行上限 MAX_WIRE：
    {"type":"hello","v":1,"from":N,"last_seq":M,"acked_seq":K,"max_line":L}   開頭一次
    {"type":"rec","v":1,"rec":{寄件匣原始記錄}}                             每筆記錄
    {"type":"hb","v":1,"at":ISO,"last_seq":M,"acked_seq":K}                  沒有新記錄時每 5 秒一行
    {"type":"error","v":1,"error":"中文原因"}                                出錯後結束
  Mac → 工作站（stdin），單行上限 MAX_IN：
    {"type":"ack","v":1,"seq":N}   確認到 N（含）；N 不得超過本次已送出的最後一筆（或 from−1）
stdin 讀到 EOF（SSH 斷了）就結束。讀 stdin 用獨立執行緒的阻塞 readline（Windows 的管道不能 select）。
"""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
from pathlib import Path

from .outbox import MAX_LINE, ChainBroken, Outbox, OutboxError, atomic_write_json, iso

PROTO = 1
COLLECTION_CAP = "collection_v1"
MAX_WIRE = MAX_LINE + 512
MAX_IN = 16 * 1024               # 11 個品種各有 16 個券商別名時，採集設定仍須能用單行傳送
HEARTBEAT_S = 5.0


def wire(obj: dict, limit: int = MAX_WIRE) -> bytes:
    line = (json.dumps(obj, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(line) > limit:
        raise ValueError("協議行超過上限")
    return line


def parse_in(line: bytes) -> int:
    """解析 Mac 送來的一行；回傳 ack 的 seq。格式不對 ⟹ ValueError。"""
    msg = parse_client_msg(line)
    if msg["type"] != "ack":
        raise ValueError("只接受 {type:ack, v:1, seq:N}")
    return msg["seq"]


def parse_client_msg(line: bytes) -> dict:
    """解析 Mac 送來的一行（ack 或 collection）。格式不對 ⟹ ValueError。"""
    if len(line) > MAX_IN or not line.endswith(b"\n"):
        raise ValueError("輸入行過長或不完整")
    try:
        msg = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("輸入行不是 JSON") from None
    if not isinstance(msg, dict) or msg.get("v") != PROTO:
        raise ValueError("只接受 v:1 協議訊息")
    kind = msg.get("type")
    if kind == "ack":
        if set(msg) != {"type", "v", "seq"} or type(msg["seq"]) is not int or msg["seq"] < 0:
            raise ValueError("只接受 {type:ack, v:1, seq:N}")
        return msg
    if kind == "collection":
        if set(msg) != {"type", "v", "payload"} or not isinstance(msg.get("payload"), dict):
            raise ValueError("只接受 {type:collection, v:1, payload:{...}}")
        return msg
    raise ValueError("只接受 {type:ack, v:1, seq:N}")


def _market_diagnostic(ecfg):
    """僅回傳行情服務的狀態，不帶帳戶、報價、進程清單或任何認證資訊。"""
    import os
    import subprocess

    from .outbox import parse_iso
    try:
        state = json.loads(ecfg.status_file.read_text(encoding="utf-8"))
        if not 0 <= time.time() - parse_iso(state["now"]) < max(15, 3 * ecfg.status_every_s):
            return "receiver_stopped"
    except FileNotFoundError:
        return "receiver_stopped"
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return "unknown"
    if os.name != "nt":
        return "listening"
    try:
        check = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "if (Get-Process -Name terminal -ErrorAction SilentlyContinue) { 'open' } else { 'closed' }"],
            capture_output=True, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW)
        if check.returncode == 0 and check.stdout.strip() == b"closed":
            return "mt4_stopped"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "listening"


def follow(outbox: Outbox, from_seq: int, inp, out, *, heartbeat_s: float = HEARTBEAT_S, poll_s: float = 0.2,
           max_batch: int = 200, stop: threading.Event | None = None, clock=time.monotonic, diagnostic=None,
           collection_path: Path | None = None) -> int:
    """inp / out 是二進位串流。回傳碼：0 正常結束（stdin EOF、stop、對方關管道），2 協議或鏈錯誤。"""
    if type(from_seq) is not int or from_seq < 1:
        raise ValueError("--from 必須是 ≥ 1 的整數")
    stop = stop or threading.Event()
    inbox: queue.Queue = queue.Queue()
    pending: list = []
    sent_max = from_seq - 1

    def reader():
        try:
            while True:
                line = inp.readline(MAX_IN + 1)
                if not line:
                    break
                inbox.put(line)
        except (OSError, ValueError) as e:
            inbox.put(e)
        finally:
            inbox.put(None)

    last_check = -float("inf")
    previous = None

    def emit(obj):
        nonlocal last_check, previous
        if diagnostic and obj["type"] in ("hello", "hb"):
            if clock() - last_check >= 15:
                previous, last_check = diagnostic(), clock()
            obj["market"] = previous
        out.write(wire(obj))
        out.flush()

    threading.Thread(target=reader, name="edge-follow-stdin", daemon=True).start()
    try:
        try:
            outbox.touch_contact()
        except OutboxError:
            pass
        ack = outbox.acked()["acked_seq"]
        hello_msg = {"type": "hello", "v": PROTO, "from": from_seq, "last_seq": outbox.tail_seq(),
                     "acked_seq": ack, "max_line": MAX_WIRE}
        if collection_path is not None:
            hello_msg["caps"] = [COLLECTION_CAP]
        emit(hello_msg)
        nxt, last_out = from_seq, clock()
        while not stop.is_set():
            # 先處理 Mac 的確認與熱同步訊息
            while True:
                if pending:
                    item = pending.pop(0)
                else:
                    try:
                        item = inbox.get_nowait()
                    except queue.Empty:
                        break
                if item is None:
                    return 0
                if isinstance(item, Exception):
                    raise ValueError(f"讀 stdin 失敗：{item}")
                if collection_path is None:
                    seq = parse_in(item)
                    if seq > sent_max:
                        raise ValueError(f"ack {seq} 超過本次已送出的最後一筆 {sent_max}")
                    outbox.ack(seq)
                else:
                    msg = parse_client_msg(item)
                    if msg["type"] == "ack":
                        seq = msg["seq"]
                        if seq > sent_max:
                            raise ValueError(f"ack {seq} 超過本次已送出的最後一筆 {sent_max}")
                        outbox.ack(seq)
                    elif msg["type"] == "collection":
                        from ..bridge.collection import validate_payload
                        validated = validate_payload(msg["payload"])
                        try:
                            atomic_write_json(Path(collection_path), validated)
                        except OSError as exc:
                            raise OutboxError(f"寫入採集設定失敗：{exc}") from None
            recs = outbox.read(nxt, max_batch)
            for r in recs:
                if r["seq"] != nxt and nxt != from_seq:
                    raise ChainBroken(f"讀到的 seq {r['seq']} 不是預期的 {nxt}")
                emit({"type": "rec", "v": PROTO, "rec": r})
                nxt = r["seq"] + 1
                sent_max = r["seq"]
                last_out = clock()
            if recs:
                continue
            if clock() - last_out >= heartbeat_s:
                emit({"type": "hb", "v": PROTO, "at": iso(time.time()), "last_seq": outbox.tail_seq(),
                      "acked_seq": outbox.acked()["acked_seq"]})
                last_out = clock()
            try:
                pending.append(inbox.get(timeout=poll_s))     # 下一輪統一處理
            except queue.Empty:
                pass
        return 0
    except (BrokenPipeError, ConnectionResetError):
        return 0
    except (ValueError, ChainBroken, OutboxError) as e:
        try:
            emit({"type": "error", "v": PROTO, "error": str(e)[:500]})
        except (OSError, ValueError):
            pass
        return 2


def main(from_seq: int) -> int:
    from .settings import load
    ecfg, _ = load()
    ob = Outbox(ecfg.outbox_dir, writer=False, retention_days=ecfg.retention_days)
    diagnostic = (lambda: _market_diagnostic(ecfg)) if ecfg.workstation == "windows-mt4" else None
    collection_path = ecfg.bridge_state.parent / "live_collection.json"
    return follow(ob, from_seq, sys.stdin.buffer, sys.stdout.buffer, diagnostic=diagnostic,
                  collection_path=collection_path)
