"""寄件匣：只追加、雜湊鏈的 JSONL，按 UTC 日期分段（outbox-YYYYMMDD.jsonl）。

每行一筆記錄（鍵排序、緊湊、純 ASCII）：
    {"at":ISO, "body":base64, "h":hex, "kind":str, "path":str, "prev":hex, "seq":int}
- seq：從 1 起連續遞增，跨段不斷。
- at：工作站接收時刻（UTC ISO，微秒）。
- prev：上一筆的 h；第一筆是 64 個 0（或 base.json 記下的、已刪段最後一筆的 h）。
- h = sha256(prev + 規範化內容)，規範化內容 = {seq, at, kind, path, body} 鍵排序緊湊 JSON。

寫入：寫行 → flush → fsync（Windows 上 os.fsync 即 FlushFileBuffers）。寫失敗就截回寫前長度。
開檔復原（寫者）：末行沒有換行 ⟹ 截掉殘行，並追加一筆 kind=outbox_recovered 的事件記錄。
鏈斷（seq 不連續、prev 接不上、h 算不對、行不是合法記錄）⟹ 標記損壞，拒絕再追加（寧停不錯）。
確認（ack）：記在 ack.json，只增不減；可多進程（follow 與執行器）共用，用 .ack.lock 串行。
保留：段的日期早於 retention_days 且段內最大 seq ≤ 已確認，才可從最舊的段起依序刪；
      刪前先把該段最後一筆的 (seq, h) 寫進 base.json，鏈驗證從那裡接。未確認的段永不刪，只告警。
單寫者：進程內 RLock ＋ .writer.lock 檔案鎖（非阻塞，拿不到就報錯）。讀者不拿寫者鎖。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .filelock import FileLock, LockHeld

GENESIS = "0" * 64
MAX_LINE = 1_200_000              # 512 KB 請求體的 base64 約 700 KB，留足信封餘量
SEG_RE = re.compile(r"outbox-(\d{8})\.jsonl\Z")
ACK_FILE = "ack.json"
BASE_FILE = "base.json"
WRITER_LOCK = ".writer.lock"
ACK_LOCK = ".ack.lock"
EVENT_RECOVERED = "outbox_recovered"
FIELDS = ("seq", "at", "kind", "path", "body", "prev", "h")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_KIND = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")


class OutboxError(Exception):
    pass


class ChainBroken(OutboxError):
    pass


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="microseconds")


def parse_iso(s: str) -> float:
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("時刻必須帶時區")
    return d.timestamp()


def segment_name(epoch: float) -> str:
    return "outbox-" + datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%d") + ".jsonl"


def canonical(rec: dict) -> bytes:
    return json.dumps({k: rec[k] for k in ("seq", "at", "kind", "path", "body")}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True).encode("ascii")


def record_hash(prev: str, rec: dict) -> str:
    return hashlib.sha256(prev.encode("ascii") + canonical(rec)).hexdigest()


def encode_line(rec: dict) -> bytes:
    return (json.dumps({k: rec[k] for k in FIELDS}, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True) + "\n").encode("ascii")


def check_record(rec) -> dict:
    """結構檢查（不看鏈）：鍵集合、型別、h 是否等於重算值。"""
    if not isinstance(rec, dict) or set(rec) != set(FIELDS):
        raise ChainBroken("記錄的欄位不對")
    if type(rec["seq"]) is not int or rec["seq"] < 1:
        raise ChainBroken("seq 必須是正整數")
    for k in ("at", "kind", "path", "body", "prev", "h"):
        if not isinstance(rec[k], str):
            raise ChainBroken(f"{k} 必須是字串")
    if not _KIND.fullmatch(rec["kind"]) or len(rec["path"]) > 64:
        raise ChainBroken("kind / path 格式不對")
    if not _HEX64.fullmatch(rec["prev"]) or not _HEX64.fullmatch(rec["h"]):
        raise ChainBroken("prev / h 必須是 64 位小寫十六進位")
    try:
        parse_iso(rec["at"])
    except ValueError:
        raise ChainBroken("at 不是帶時區的 ISO 時刻") from None
    if record_hash(rec["prev"], rec) != rec["h"]:
        raise ChainBroken(f"seq {rec['seq']} 的 h 與內容不符")
    return rec


def decode_body(rec: dict) -> bytes:
    return base64.b64decode(rec["body"], validate=True)


def _parse_line(line: bytes) -> dict:
    try:
        return check_record(json.loads(line))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ChainBroken("行不是合法 JSON") from None


def _fsync_dir(d: Path):
    if os.name == "nt":                        # Windows 不能對目錄 fsync；NTFS 的中繼資料有日誌
        return
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_json(path: Path, obj: dict, *, retries: int = 20):
    """暫存檔 → fsync → os.replace。Windows 上目標正被別人讀時 replace 會短暫失敗，重試。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    for i in range(retries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == retries - 1:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            time.sleep(0.05)


def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _last_newline(f, size: int) -> int:
    """回傳最後一個換行之後的位置（0 = 沒有換行）。從檔尾倒著讀。"""
    pos = size
    while pos > 0:
        n = min(65536, pos)
        pos -= n
        f.seek(pos)
        chunk = f.read(n)
        i = chunk.rfind(b"\n")
        if i >= 0:
            return pos + i + 1
    return 0


class Outbox:
    def __init__(self, root: Path, *, writer: bool = False, retention_days: int = 30, now=time.time):
        self.dir = Path(root)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.writer = writer
        self.retention_days = int(retention_days)
        self.now = now
        self._lock = threading.RLock()
        self._flock: FileLock | None = None
        self._fh = None
        self._fh_name: str | None = None
        self.broken: str | None = None
        self.recovered: list[dict] = []
        self.segments: list[dict] = []          # [{name, first_seq, last_seq, last_h, bytes}]
        self.last_seq = 0
        self.last_h = GENESIS
        self.last_at: str | None = None
        self._first_cache: dict[str, tuple[int, int]] = {}   # 讀者：段名 → (大小, 首筆 seq)
        self._hint: tuple[str, int, int] | None = None       # 讀者：(段名, 位元組位置, 該處的下一個 seq)
        if writer:
            try:
                self._flock = FileLock(self.dir / WRITER_LOCK).acquire(note=str(os.getpid()))
            except LockHeld as e:
                raise OutboxError(f"寄件匣已有別的寫者：{e}") from None
            try:
                self._recover_tail()
                self._drop_empty_segments()
                self._scan()
                if self.recovered and not self.broken:
                    for r in self.recovered:
                        self.append(EVENT_RECOVERED, "", json.dumps(r, ensure_ascii=False).encode("utf-8"),
                                    self.now())
            except BaseException:
                self.close()
                raise
        else:
            self._scan()

    # ── 段 ────────────────────────────────────────────────
    def _segment_paths(self) -> list[Path]:
        try:
            names = sorted(n for n in os.listdir(self.dir) if SEG_RE.fullmatch(n))
        except FileNotFoundError:
            return []
        return [self.dir / n for n in names]

    def base(self) -> tuple[int, str]:
        b = _read_json(self.dir / BASE_FILE)
        seq, h = b.get("seq", 0), b.get("h", GENESIS)
        if type(seq) is not int or seq < 0 or not isinstance(h, str) or not _HEX64.fullmatch(h):
            raise ChainBroken("base.json 內容不對")
        return seq, h

    def _recover_tail(self):
        for p in reversed(self._segment_paths()):
            size = p.stat().st_size
            if size == 0:
                continue
            with open(p, "r+b") as f:
                f.seek(size - 1)
                if f.read(1) == b"\n":
                    return
                keep = _last_newline(f, size)
                f.truncate(keep)
                f.flush()
                os.fsync(f.fileno())
            self.recovered.append({"segment": p.name, "dropped_bytes": size - keep, "kept_bytes": keep})
            return

    def _drop_empty_segments(self):
        for p in self._segment_paths():
            if p.stat().st_size == 0:
                p.unlink()

    def _scan(self):
        """從 base 起逐行驗整條鏈，建索引。讀者容許最後一段末尾有寫到一半的行（不計入）。"""
        with self._lock:
            self.segments, self.broken = [], None
            try:
                seq, h = self.base()
            except ChainBroken as e:
                self.broken = str(e)
                return
            last_at = None
            paths = self._segment_paths()
            for i, p in enumerate(paths):
                info = {"name": p.name, "first_seq": None, "last_seq": None, "last_h": None, "bytes": 0}
                with open(p, "rb") as f:
                    pos = 0
                    for line in f:
                        if not line.endswith(b"\n"):
                            if self.writer or i != len(paths) - 1:
                                self.broken = f"{p.name} 有不完整的行（位置 {pos}）"
                            break
                        try:
                            rec = _parse_line(line)
                            if rec["seq"] != seq + 1 or rec["prev"] != h:
                                raise ChainBroken(f"seq {rec['seq']} 接不上（應為 {seq + 1}，prev 應接 {h[:12]}…）")
                        except ChainBroken as e:
                            self.broken = f"{p.name} 位置 {pos}：{e}"
                            break
                        seq, h, last_at = rec["seq"], rec["h"], rec["at"]
                        if info["first_seq"] is None:
                            info["first_seq"] = seq
                        info["last_seq"], info["last_h"] = seq, h
                        pos += len(line)
                    info["bytes"] = pos
                if info["first_seq"] is not None:
                    self.segments.append(info)
                if self.broken:
                    break
            self.last_seq, self.last_h, self.last_at = seq, h, last_at

    # ── 寫 ────────────────────────────────────────────────
    def _handle(self, name: str):
        if self._fh_name == name and self._fh is not None:
            return self._fh
        if self._fh is not None:
            self._fh.close()
            self._fh, self._fh_name = None, None
        path = self.dir / name
        new = not path.exists()
        self._fh = open(path, "ab")
        self._fh_name = name
        if new:
            _fsync_dir(self.dir)
        return self._fh

    def append(self, kind: str, path: str, body: bytes, at: float) -> dict:
        if not self.writer:
            raise OutboxError("讀者不能追加")
        with self._lock:
            if self.broken:
                raise ChainBroken(f"寄件匣鏈已損壞，拒絕追加：{self.broken}")
            rec = {"seq": self.last_seq + 1, "at": iso(at), "kind": kind, "path": path,
                   "body": base64.b64encode(body).decode("ascii"), "prev": self.last_h}
            rec["h"] = record_hash(rec["prev"], rec)
            check_record(rec)
            line = encode_line(rec)
            if len(line) > MAX_LINE:
                raise OutboxError(f"記錄太長（{len(line)} 位元組，上限 {MAX_LINE}）")
            name = segment_name(at)
            if self.segments and name < self.segments[-1]["name"]:
                name = self.segments[-1]["name"]          # 時鐘倒退：不回頭寫舊段
            f = self._handle(name)
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            try:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            except OSError as e:
                try:
                    f.truncate(pos)
                    f.flush()
                    os.fsync(f.fileno())
                except OSError:
                    self.broken = f"寫入失敗且無法截回：{e}"
                raise OutboxError(f"寄件匣寫入失敗：{e}") from e
            if not self.segments or self.segments[-1]["name"] != name:
                self.segments.append({"name": name, "first_seq": rec["seq"], "last_seq": None,
                                      "last_h": None, "bytes": 0})
            s = self.segments[-1]
            s["last_seq"], s["last_h"], s["bytes"] = rec["seq"], rec["h"], pos + len(line)
            self.last_seq, self.last_h, self.last_at = rec["seq"], rec["h"], rec["at"]
            return rec

    # ── 讀 ────────────────────────────────────────────────
    def _first_seq(self, p: Path) -> int | None:
        try:
            size = p.stat().st_size
        except FileNotFoundError:
            return None
        hit = self._first_cache.get(p.name)
        if hit and hit[1] is not None:
            return hit[1]
        first = None
        with open(p, "rb") as f:
            line = f.readline(MAX_LINE + 1)
            if line.endswith(b"\n"):
                try:
                    first = json.loads(line)["seq"]
                except (ValueError, KeyError, TypeError):
                    first = None
        self._first_cache[p.name] = (size, first)
        return first

    def read(self, from_seq: int, max_n: int = 100) -> list[dict]:
        """從 from_seq（含）起最多讀 max_n 筆。只回完整的行；from_seq 早於最舊段 ⟹ 從最舊的一筆起。"""
        if type(from_seq) is not int or from_seq < 1 or max_n < 1:
            raise ValueError("from_seq 必須 ≥ 1，max_n ≥ 1")
        with self._lock:
            paths = self._segment_paths()
            if not paths:
                return []
            start_i, start_pos = 0, 0
            hint = self._hint
            names = [p.name for p in paths]
            if hint and hint[2] == from_seq and hint[0] in names:
                start_i, start_pos = names.index(hint[0]), hint[1]
            else:
                for i, p in enumerate(paths):
                    fs = self._first_seq(p)
                    if fs is not None and fs <= from_seq:
                        start_i = i
            out: list[dict] = []
            for i in range(start_i, len(paths)):
                p = paths[i]
                pos = start_pos if i == start_i else 0
                try:
                    f = open(p, "rb")
                except FileNotFoundError:
                    continue
                with f:
                    f.seek(pos)
                    while len(out) < max_n:
                        line = f.readline(MAX_LINE + 1)
                        if not line or not line.endswith(b"\n"):
                            break                     # 檔尾或寫到一半的行：下次再讀
                        rec = _parse_line(line)
                        pos += len(line)
                        if rec["seq"] >= from_seq:
                            out.append(rec)
                    self._hint = (p.name, pos, (out[-1]["seq"] + 1) if out else from_seq)
                if len(out) >= max_n:
                    break
            if out:
                self._hint = (self._hint[0], self._hint[1], out[-1]["seq"] + 1)
            return out

    def tail_seq(self) -> int:
        """磁碟上最後一筆完整記錄的 seq（讀者用；寫者直接看 last_seq）。"""
        if self.writer:
            return self.last_seq
        for p in reversed(self._segment_paths()):
            with open(p, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                end = _last_newline(f, size)
                if end == 0:
                    continue
                start = _last_newline(f, end - 1)
                f.seek(start)
                try:
                    return int(json.loads(f.read(end - start))["seq"])
                except (ValueError, KeyError, TypeError):
                    raise ChainBroken(f"{p.name} 最後一行讀不懂") from None
        return self.base()[0]

    def verify(self) -> dict:
        """從磁碟重驗整條鏈。寫者驗出損壞 ⟹ 之後拒絕追加（寧停不錯）。"""
        with self._lock:
            self._scan()
            try:
                base_seq = self.base()[0]
            except ChainBroken:
                base_seq = None
            return {"ok": self.broken is None, "error": self.broken, "base_seq": base_seq,
                    "first_seq": self.segments[0]["first_seq"] if self.segments else None,
                    "last_seq": self.last_seq, "segments": len(self.segments)}

    # ── 確認與聯繫 ───────────────────────────────────────
    def acked(self) -> dict:
        a = _read_json(self.dir / ACK_FILE)
        seq = a.get("acked_seq", 0)
        return {"acked_seq": seq if type(seq) is int and seq >= 0 else 0,
                "acked_at": a.get("acked_at"), "last_contact": a.get("last_contact")}

    def _update_ack(self, fn):
        lock = FileLock(self.dir / ACK_LOCK)
        deadline = time.monotonic() + 5
        while True:
            try:
                lock.acquire()
                break
            except LockHeld:
                if time.monotonic() > deadline:
                    raise OutboxError("拿不到 ack 鎖") from None
                time.sleep(0.02)
        try:
            cur = self.acked()
            new = fn(dict(cur))
            if new != cur:
                atomic_write_json(self.dir / ACK_FILE, new)
            return new
        finally:
            lock.release()

    def ack(self, seq: int) -> int:
        """確認到 seq（含）。只增不減；超過已有的最後一筆 ⟹ 報錯。回傳確認後的值。"""
        if type(seq) is not int or seq < 0:
            raise ValueError("ack 的 seq 必須是非負整數")
        if seq > self.tail_seq():
            raise OutboxError(f"ack {seq} 超過寄件匣最後一筆")
        t = iso(self.now())

        def upd(cur):
            if seq > cur["acked_seq"]:
                cur["acked_seq"], cur["acked_at"] = seq, t
            cur["last_contact"] = t
            return cur
        return self._update_ack(upd)["acked_seq"]

    def touch_contact(self):
        t = iso(self.now())

        def upd(cur):
            cur["last_contact"] = t
            return cur
        self._update_ack(upd)

    # ── 保留 ─────────────────────────────────────────────
    def prune(self) -> dict:
        """刪除超過保留天數且已確認的段（從最舊起，遇到不能刪的就停）。回傳 {deleted, blocked_unacked}。"""
        if not self.writer:
            raise OutboxError("只有寫者能清理")
        with self._lock:
            if self.broken:
                return {"deleted": [], "blocked_unacked": []}
            acked = self.acked()["acked_seq"]
            cutoff = (datetime.fromtimestamp(self.now(), timezone.utc)
                      - timedelta(days=self.retention_days)).strftime("%Y%m%d")
            deleted, blocked = [], []
            while len(self.segments) > 1:
                s = self.segments[0]
                day = SEG_RE.fullmatch(s["name"]).group(1)
                if day >= cutoff:
                    break
                if s["last_seq"] > acked:
                    blocked = [x["name"] for x in self.segments[:-1]
                               if SEG_RE.fullmatch(x["name"]).group(1) < cutoff and x["last_seq"] > acked]
                    break
                atomic_write_json(self.dir / BASE_FILE, {"seq": s["last_seq"], "h": s["last_h"],
                                                         "segment": s["name"], "at": iso(self.now())})
                (self.dir / s["name"]).unlink()
                self._first_cache.pop(s["name"], None)
                deleted.append(s["name"])
                self.segments.pop(0)
            return {"deleted": deleted, "blocked_unacked": blocked}

    def overdue_unacked(self) -> list[str]:
        cutoff = (datetime.fromtimestamp(self.now(), timezone.utc)
                  - timedelta(days=self.retention_days)).strftime("%Y%m%d")
        acked = self.acked()["acked_seq"]
        return [s["name"] for s in self.segments[:-1]
                if SEG_RE.fullmatch(s["name"]).group(1) < cutoff and s["last_seq"] > acked]

    def stats(self) -> dict:
        with self._lock:
            acked = self.acked()["acked_seq"]
            return {"last_seq": self.last_seq, "last_at": self.last_at, "segments": len(self.segments),
                    "bytes": sum(s["bytes"] for s in self.segments),
                    "unacked": max(0, self.last_seq - acked)}

    def close(self):
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh, self._fh_name = None, None
            if self._flock is not None:
                self._flock.release()
                self._flock = None
