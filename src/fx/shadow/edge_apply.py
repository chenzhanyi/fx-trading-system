"""E2 Mac 端併帳器：把工作站寄件匣鏡像裡的影子記錄併入目標帳本（設計 §10.4）。

登記 ``<影子根>/_edge.json``：``{管道: {"host": 工作站, "phase": "parallel"|"handover"|"edge", "since": ISO}}``
- parallel：目標 ``<edge 資料夾>/<工作站>/shadow/<管道>/ledger.sqlite3``（seed 建立，與 Mac 帳本同一快照起點），
  Mac 照常推進自己的帳本。
- edge：目標就是 ``<影子根>/<管道>/ledger.sqlite3``；Mac 不再推進，寫入照 Mac 其他帳本寫入一樣走寫租約與寫入紀錄。
- handover：seed 正在交接。遇到這條管道的記錄 ⟹ 本輪停在它前面（游標不越過），交接完成後再處理。
- 未登記（或登記在別的工作站）：略過。

游標 ``<edge 資料夾>/<工作站>/shadow_apply.json`` 記 (seq, h)：
- 讀鏡像時要求 seq 連續、prev 接得上；
- 未收齊的分片組：游標停在該組第一片之前，重啟後從那裡重讀、重建緩衝；期間其他管道已併入的組重讀時
  是「重複」，原樣略過（冪等）。

寫入規則（每組一個寫交易）：identity 不符 ⟹ 告警；counts == base ⟹ 接續檢查＋重放核對＋寫入；
counts 已超過 base 且行內容相同 ⟹ 重複略過；其他 ⟹ 告警。告警寫 ``shadow_alarm.json``（每管道一條、保留最早），
該管道停止併帳、不覆蓋帳本；恢復方式是 retire 後重新 seed（seed 會清掉該管道的告警）。
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from ..edge import shadow_protocol as sp
from ..edge.outbox import ChainBroken, SEG_RE, atomic_write_json, check_record, decode_body

REGISTRY = "_edge.json"
PHASES = ("parallel", "handover", "edge")
ENTRY_KEYS = {"host", "phase", "since"}
CURSOR_FILE = "shadow_apply.json"
ALARM_FILE = "shadow_alarm.json"
LOCK_DIR = ".edge-locks"
VERIFY_MISMATCH = "工作站帳本與 Mac 重放不符"
MAX_RECORDS_PER_ROUND = 5000
ROUND_BUDGET_S = 20.0


class RegistryError(ValueError):
    """登記檔格式不對：報錯，不猜。"""


class _Halt(Exception):
    """該管道停止併帳的原因（寫告警）。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ── 登記 ─────────────────────────────────────────────────
def registry_path(root) -> Path:
    return Path(root) / REGISTRY


def validate_registry(data) -> dict:
    from .runner import ID_RE
    if not isinstance(data, dict):
        raise RegistryError("登記檔必須是物件")
    for name, entry in data.items():
        if not isinstance(name, str) or not ID_RE.fullmatch(name):
            raise RegistryError(f"管道代號不合法：{name!r}")
        if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
            raise RegistryError(f"{name}：登記須恰好有 host、phase、since")
        if not isinstance(entry["host"], str) or not ID_RE.fullmatch(entry["host"]):
            raise RegistryError(f"{name}：host 不合法")
        if entry["phase"] not in PHASES:
            raise RegistryError(f"{name}：phase 必須是 {'／'.join(PHASES)}")
        try:
            stamp = datetime.fromisoformat(str(entry["since"]).replace("Z", "+00:00"))
        except ValueError:
            raise RegistryError(f"{name}：since 不是 ISO 時刻") from None
        if not isinstance(entry["since"], str) or stamp.tzinfo is None:
            raise RegistryError(f"{name}：since 必須帶時區")
    return data


def read_registry(root) -> dict:
    """沒有登記檔 ⟹ {}；讀不懂 ⟹ RegistryError。"""
    path = registry_path(root)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RegistryError(f"{path} 不是合法 JSON：{exc}") from None
    return validate_registry(data)


@contextmanager
def _flock(path: Path, *, blocking=True, timeout=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        if blocking and timeout is None:
            fcntl.flock(stream, fcntl.LOCK_EX)
            held = True
        else:
            deadline = time.monotonic() + (timeout or 0)
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = True
                    break
                except BlockingIOError:
                    if not blocking or time.monotonic() >= deadline:
                        held = False
                        break
                    time.sleep(0.05)
        try:
            yield held
        finally:
            if held:
                fcntl.flock(stream, fcntl.LOCK_UN)


def update_registry(root, fn) -> dict:
    """讀 → fn(dict) 改 → 驗 → 原子寫（串行化，seed／retire 用）。fn 回傳新 dict。"""
    root = Path(root)
    with _flock(root / LOCK_DIR / "_registry.lock"):
        current = read_registry(root)
        new = validate_registry(fn(dict(current)))
        if new:
            atomic_write_json(registry_path(root), new)
        else:
            registry_path(root).unlink(missing_ok=True)
        return new


@contextmanager
def tick_lock(root, name, *, blocking=False, timeout=None):
    """每管道一把獨占鎖：Mac 的 tick（含錯誤狀態寫入）與 seed 的快照、併帳器的寫入互斥。yield 是否拿到。"""
    with _flock(Path(root) / LOCK_DIR / f"{name}.lock", blocking=blocking, timeout=timeout) as held:
        yield held


def edge_owned(entry) -> bool:
    """Mac 不推進這條管道（交接中或權威在工作站）。"""
    return bool(entry) and entry.get("phase") in ("handover", "edge")


# ── 路徑 ─────────────────────────────────────────────────
def edge_data_dir(settings: dict | None = None) -> Path:
    """與 fx edge pull 同一取法：FX_EDGE_PULL_DIR > edge.pull.data_dir > data/edge（相對專案根）。"""
    from ..data import config
    settings = config.settings() if settings is None else settings
    pull = ((settings.get("edge") or {}).get("pull") or {})
    raw = Path(os.environ.get("FX_EDGE_PULL_DIR") or pull.get("data_dir") or "data/edge")
    return raw if raw.is_absolute() else config.ROOT / raw


def parallel_dir(data_dir, host, name) -> Path:
    return Path(data_dir) / host / "shadow" / name


def target_dir(root, data_dir, name, entry) -> Path | None:
    if entry["phase"] == "parallel":
        return parallel_dir(data_dir, entry["host"], name)
    if entry["phase"] == "edge":
        return Path(root) / name
    return None


# ── 告警 ─────────────────────────────────────────────────
def read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_alarms(host_dir) -> dict:
    return read_json(Path(host_dir) / ALARM_FILE)


def write_alarm(host_dir, name, entry, reason, *, seq=None):
    """每管道一條，保留最早的原因（同一次登記內）。"""
    path = Path(host_dir) / ALARM_FILE
    with _flock(Path(host_dir) / ".shadow_alarm.lock"):
        alarms = read_alarms(host_dir)
        old = alarms.get(name)
        if isinstance(old, dict) and old.get("since") == entry.get("since"):
            return old
        alarms[name] = {"at": now_iso(), "reason": str(reason)[:2000], "seq": seq,
                        "phase": entry.get("phase"), "since": entry.get("since")}
        atomic_write_json(path, alarms)
    print(f"工作站影子 {name}（{entry.get('host')}）停止併帳：{reason}", file=sys.stderr, flush=True)
    return alarms[name]


def clear_alarm(host_dir, name):
    path = Path(host_dir) / ALARM_FILE
    if not path.exists():
        return
    with _flock(Path(host_dir) / ".shadow_alarm.lock"):
        alarms = read_alarms(host_dir)
        if alarms.pop(name, None) is not None:
            if alarms:
                atomic_write_json(path, alarms)
            else:
                path.unlink(missing_ok=True)


def active_alarm(alarms, name, entry):
    item = alarms.get(name)
    return item if isinstance(item, dict) and item.get("since") == entry.get("since") else None


# ── 鏡像讀者 ─────────────────────────────────────────────
class MirrorReader:
    """讀 data/edge/<工作站>/outbox/ 的同名分段；只回完整的行，記住讀到哪裡。"""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.hint = None                          # (段名, 位元組位置, 該處的下一個 seq)

    def _segments(self):
        try:
            names = sorted(n for n in os.listdir(self.dir) if SEG_RE.fullmatch(n))
        except FileNotFoundError:
            return []
        return names

    def _first_seq(self, name):
        with open(self.dir / name, "rb") as stream:
            line = stream.readline()
        if not line.endswith(b"\n"):
            return None
        try:
            return int(json.loads(line)["seq"])
        except (ValueError, KeyError, TypeError):
            raise ChainBroken(f"{name} 第一行讀不懂") from None

    def read(self, after_seq: int, max_n: int):
        """回傳 [(記錄, (段名, 行尾位置))]，seq > after_seq，最多 max_n 筆。"""
        names = self._segments()
        if not names:
            return []
        if self.hint and self.hint[2] == after_seq + 1 and self.hint[0] in names:
            start_i, start_pos = names.index(self.hint[0]), self.hint[1]
        else:
            start_i, start_pos = 0, 0
            for i, name in enumerate(names):
                first = self._first_seq(name)
                if first is not None and first <= after_seq + 1:
                    start_i = i
        out = []
        for i in range(start_i, len(names)):
            pos = start_pos if i == start_i else 0
            try:
                stream = open(self.dir / names[i], "rb")
            except FileNotFoundError:
                continue
            with stream:
                stream.seek(pos)
                while len(out) < max_n:
                    line = stream.readline()
                    if not line or not line.endswith(b"\n"):
                        break
                    pos += len(line)
                    try:
                        rec = check_record(json.loads(line))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise ChainBroken(f"{names[i]} 有讀不懂的行：{exc}") from None
                    if rec["seq"] > after_seq:
                        out.append((rec, (names[i], pos)))
            if len(out) >= max_n:
                break
        return out

    def last_seq(self) -> int | None:
        names = self._segments()
        for name in reversed(names):
            data = (self.dir / name).read_bytes()
            end = data.rfind(b"\n")
            if end < 0:
                continue
            start = data.rfind(b"\n", 0, end) + 1
            try:
                return int(json.loads(data[start:end])["seq"])
            except (ValueError, KeyError, TypeError):
                return None
        return None


# ── 重放核對 ─────────────────────────────────────────────
def _bars_frame(rows: list) -> pd.DataFrame:
    """與 Journal._market 同一解法。"""
    from .execution import BAR_COLUMNS
    frame = pd.DataFrame([json.loads(row) for _, row in rows], columns=BAR_COLUMNS)
    for name in ("time", "recv_time"):
        frame[name] = pd.to_datetime(frame[name], utc=True, format="mixed").dt.as_unit("ns")
    return frame


COT_FIELDS = ("cot_live_manifest_sha256", "cot_extension_manifest_sha256", "cot_composite_manifest_sha256")


class Replay:
    """Mac 自己的一份執行器：建法與核對同 Pipeline.__init__；之後只用新增 K 線推進（不整段重放）。"""

    def __init__(self, journal, incremental_bars=False, incremental_bars_audit_every=0):
        from .execution import incremental_options
        from .journal import encode
        from .runner import _check_cot_replay, _new_execution, _replay_execution, _with_runtime_options
        saved = journal.read_snapshot(limit=-1, replay=True)
        self.config, self.status = saved["config"], saved["status"]
        incremental_bars, every = incremental_options({"incremental_bars": incremental_bars,
                                                       "incremental_bars_audit_every": incremental_bars_audit_every})
        options = {"incremental_bars": incremental_bars, "incremental_bars_audit_every": every}
        if incremental_bars:
            options["incremental_bars_audit_rounds"] = self.status.get("incremental_bars_audit_rounds", 0)
        self.run_settings = _with_runtime_options(self.config, options)
        for field in COT_FIELDS:
            if self.status.get(field):
                self.run_settings[field] = self.status[field]
        self.market = saved["market"]
        self.counts = {kind: len(saved[kind]) for kind in sp.LEDGER_KINDS}
        self.execution = _new_execution(journal, self.run_settings)
        if not self.market.empty:
            _replay_execution(self.execution, self.market, incremental=incremental_bars)
            if encode(self.execution.snapshot()) != encode(self.status.get("execution")):
                raise _Halt(f"{VERIFY_MISMATCH}：重放後的持倉或賬戶狀態與帳本不符")
            if any(encode(rows) != encode(saved[kind]) for kind, rows in self.execution.ledgers().items()):
                raise _Halt(f"{VERIFY_MISMATCH}：重放後的成交、掛單或拒單與帳本不符")
            try:
                _check_cot_replay(self.execution, self.run_settings, self.status)
            except ValueError as exc:
                raise _Halt(f"{VERIFY_MISMATCH}：{exc}") from None

    def cot_changed(self, status: dict) -> bool:
        return (self.config.get("cot_binding") is not None
                and any(status.get(f) != self.run_settings.get(f) for f in COT_FIELDS))

    def check_status(self, status: dict):
        from .journal import encode
        if self.market.empty or "execution" not in status:
            return
        if encode(self.execution.snapshot()) != encode(status["execution"]):
            raise _Halt(f"{VERIFY_MISMATCH}：狀態記錄的持倉或賬戶與 Mac 重放不同")

    def step(self, bars: list, ledger: list, status: dict):
        """推進並比對；回傳推進後的行情（呼叫方在提交成功後才 accept）。不符 ⟹ _Halt。"""
        from .journal import encode
        market = self.market
        if bars:
            new = _bars_frame(bars)
            market = new if self.market.empty else pd.concat([self.market, new], ignore_index=True)
            try:
                self.execution.advance(market)
            except Exception as exc:
                raise _Halt(f"{VERIFY_MISMATCH}：Mac 推進失敗 {type(exc).__name__}: {exc}") from None
        ledgers = self.execution.ledgers()
        for kind in sp.LEDGER_KINDS:
            want = [row for k, _, row in ledger if k == kind]
            got = [encode(row) for row in ledgers[kind][self.counts[kind]:]]
            if got != want:
                at = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
                raise _Halt(f"{VERIFY_MISMATCH}：{kind} 第 {self.counts[kind] + at} 行不同"
                            f"（工作站 {len(want)} 行、Mac {len(got)} 行）")
        if "execution" in status and encode(self.execution.snapshot()) != encode(status["execution"]):
            raise _Halt(f"{VERIFY_MISMATCH}：持倉或賬戶狀態不同")
        return market

    def accept(self, market, ledger, status):
        self.market = market
        for kind, _, _ in ledger:
            self.counts[kind] += 1
        self.status = status


# ── 每管道狀態 ───────────────────────────────────────────
class Lane:
    def __init__(self, key, target: Path):
        self.key = key                            # (host, phase, since)：登記變了就重建
        self.target = target
        self.replay: Replay | None = None
        self.times: pd.DataFrame | None = None    # 不核對時，記目標持倉單只需要時間欄
        self.config: dict | None = None
        self.applied = 0
        self.duplicates = 0


def _times(journal) -> pd.DataFrame:
    with journal.connect() as db:
        values = [t for (t,) in db.execute("SELECT time FROM bars ORDER BY time")]
    return pd.DataFrame({"time": pd.to_datetime(pd.Series(values, dtype="int64"), utc=True).dt.as_unit("ns")})


# ── 每工作站併帳器 ───────────────────────────────────────
class HostApplier:
    CONTINUE, BLOCK = "continue", "block"

    def __init__(self, owner: "EdgeApplier", host: str):
        self.owner, self.host = owner, host
        self.dir = Path(owner.data_dir) / host
        self.reader = MirrorReader(self.dir / "outbox")
        cursor = read_json(self.dir / CURSOR_FILE)
        seq, h = cursor.get("seq", 0), cursor.get("h", "0" * 64)
        if type(seq) is not int or seq < 0 or not isinstance(h, str) or len(h) != 64:
            raise ValueError(f"{self.dir / CURSOR_FILE} 讀不懂；請人工核對")
        self.pos = (seq, h)
        self.saved = (seq, h)
        self.buffers: dict[str, dict] = {}
        self.lanes: dict[str, Lane] = {}
        self.stats = {"records": 0, "shadow": 0, "applied": 0, "duplicates": 0, "skipped": 0, "blocked": 0}
        self.blocked_on = None

    # 游標：不越過任何未收齊組的起點
    def _safe_cursor(self):
        starts = [buf["start"] for buf in self.buffers.values()]
        return min(starts, key=lambda item: item[0]) if starts else self.pos

    def _save_cursor(self):
        safe = self._safe_cursor()
        if safe == self.saved:
            return
        atomic_write_json(self.dir / CURSOR_FILE, {
            "seq": safe[0], "h": safe[1], "updated_at": now_iso(),
            "read_seq": self.pos[0], "pending_groups": sorted(self.buffers),
            "applied": {name: lane.applied for name, lane in self.lanes.items()}})
        self.saved = safe

    def run_once(self, entries: dict, *, max_records=MAX_RECORDS_PER_ROUND, budget_s=ROUND_BUDGET_S):
        """entries：登記到本工作站的 {管道: 登記}。"""
        for name in list(self.lanes):
            entry = entries.get(name)
            if entry is None or self.lanes[name].key != (entry["host"], entry["phase"], entry["since"]):
                self.lanes.pop(name)
        for name in list(self.buffers):
            entry = entries.get(name)
            if entry is None or self.buffers[name]["key"] != (entry["host"], entry["phase"], entry["since"]):
                self.buffers.pop(name)
        self.blocked_on = None
        deadline = time.monotonic() + budget_s
        try:
            while time.monotonic() < deadline:
                batch = self.reader.read(self.pos[0], min(500, max_records))
                if not batch:
                    break
                for rec, where in batch:
                    if rec["seq"] != self.pos[0] + 1 or rec["prev"] != self.pos[1]:
                        raise ChainBroken(f"{self.host} 鏡像接不上：游標 seq {self.pos[0]}，讀到 seq {rec['seq']}")
                    if self._handle(rec, entries) == self.BLOCK:
                        self.stats["blocked"] += 1
                        self.blocked_on = rec["path"]
                        return
                    self.pos = (rec["seq"], rec["h"])
                    self.reader.hint = (where[0], where[1], rec["seq"] + 1)
                    self.stats["records"] += 1
                    max_records -= 1
                if max_records <= 0:
                    break
        finally:
            self._save_cursor()

    def _halt(self, name, entry, reason, rec):
        self.buffers.pop(name, None)
        self.lanes.pop(name, None)
        write_alarm(self.dir, name, entry, reason, seq=rec["seq"])

    def _handle(self, rec, entries):
        if rec["kind"] not in sp.KINDS:
            return self.CONTINUE
        self.stats["shadow"] += 1
        name = rec["path"]
        entry = entries.get(name)
        if entry is None:
            # A lost seed reply can leave a durable intent but no registry row.
            # Hold the station cursor here until that same operation is reconciled.
            from . import handoff
            from .runner import ID_RE
            if ID_RE.fullmatch(name) and handoff.pending(self.owner.root, name):
                op = handoff.read(self.owner.root, name)
                if op and op["entry"]["host"] == self.host:
                    return self.BLOCK
            self.stats["skipped"] += 1
            return self.CONTINUE
        if entry["phase"] == "handover":
            return self.BLOCK
        if active_alarm(read_alarms(self.dir), name, entry):
            self.stats["skipped"] += 1
            return self.CONTINUE
        key = (entry["host"], entry["phase"], entry["since"])
        try:
            obj = sp.parse_body(rec["kind"], decode_body(rec))
            if obj["pipeline"] != name:
                raise sp.ProtocolError(f"記錄的 pipeline {obj['pipeline']!r} 與 path 不同")
        except (sp.ProtocolError, ValueError) as exc:
            self._halt(name, entry, f"記錄 seq {rec['seq']} 讀不懂：{exc}", rec)
            return self.CONTINUE
        ident = {k: obj[k] for k in ("config_sha256", "strategy_sha256")}
        if rec["kind"] == sp.KIND_STATUS:
            outcome = self._apply(name, entry, rec, obj["base"], [], [], [], obj["status"], ident, status_only=True)
            terminal = obj.get("retirement")
            if (terminal and self.owner.verify and outcome == self.CONTINUE
                    and not active_alarm(read_alarms(self.dir), name, entry)):
                from ..edge.shadow_retirement import OP_ID
                if isinstance(terminal, dict) and OP_ID.fullmatch(str(terminal.get("operation", ""))):
                    atomic_write_json(self.dir / "retire-verified" / (name + ".json"),
                                      {"operation": terminal["operation"], "entry": entry,
                                       "seq": rec["seq"], "h": rec["h"]})
            return outcome
        part = obj["part"]
        if part == 0:
            self.buffers[name] = {"start": (rec["seq"] - 1, rec["prev"]), "key": key, "base": obj["base"],
                                  "ident": ident, "bars": [], "next": 0}
        buf = self.buffers.get(name)
        if buf is None or part != buf["next"] or buf["base"] != obj["base"] or buf["ident"] != ident:
            self._halt(name, entry, f"分片接不上：seq {rec['seq']} 是 part {part}，"
                                    f"應為 {None if buf is None else buf['next']}", rec)
            return self.CONTINUE
        if not obj["final"]:
            buf["bars"].extend(obj["bars"])
            buf["next"] += 1
            return self.CONTINUE
        # 最後一片：收齊後一次寫入。BLOCK ⟹ 緩衝原樣留著，下一輪重讀這一片再試。
        outcome = self._apply(name, entry, rec, obj["base"], buf["bars"] + obj["bars"], obj["ledger"],
                              obj["skips"], obj["status"], ident, status_only=False)
        if outcome != self.BLOCK:
            self.buffers.pop(name, None)
        return outcome

    def _lane(self, name, entry) -> Lane:
        key = (entry["host"], entry["phase"], entry["since"])
        lane = self.lanes.get(name)
        if lane is None or lane.key != key:
            lane = Lane(key, target_dir(self.owner.root, self.owner.data_dir, name, entry))
            self.lanes[name] = lane
        return lane

    def _prepare(self, lane, name, entry):
        from .journal import Journal
        journal = Journal(lane.target)
        if not journal.path.is_file():
            raise _Halt(f"目標帳本不存在：{journal.path}")
        if lane.config is None:
            lane.config, _ = journal.info()
        if self.owner.verify and lane.replay is None:
            lane.replay = Replay(journal, self.owner.incremental_bars, self.owner.incremental_bars_audit_every)
            if entry["phase"] == "edge":
                self.owner.record_targets(lane, lane.replay.status, lane.replay.market)
        elif not self.owner.verify and entry["phase"] == "edge" and lane.times is None \
                and self.owner.targets is not None:
            lane.times = _times(journal)
            self.owner.record_targets(lane, journal.info()[1], lane.times)
        return journal

    def _apply(self, name, entry, rec, base, bars, ledger, skips, status, ident, *, status_only):
        lane = self._lane(name, entry)
        try:
            with tick_lock(self.owner.root, name) as held:
                if not held:
                    return self.BLOCK                # seed 正在拿這條管道：下一輪再來
                journal = self._prepare(lane, name, entry)
                outcome = self._write(lane, journal, name, entry, base, bars, ledger, skips, status, ident,
                                      status_only=status_only)
        except _Halt as exc:
            self._halt(name, entry, str(exc), rec)
            return self.CONTINUE
        except (OSError, sqlite3.OperationalError) as exc:
            # 暫時性的（鎖、磁碟）：不告警，停在這筆之前，下一輪從帳本重建後重試（已寫入的會被認成重複）。
            self.lanes.pop(name, None)
            self.owner.note_error(f"{self.host}/{name}", f"{type(exc).__name__}: {exc}")
            return self.BLOCK
        except Exception as exc:
            from ..operations.admission import AdmissionClosed
            if isinstance(exc, AdmissionClosed):
                raise
            self._halt(name, entry, f"併帳失敗 {type(exc).__name__}: {exc}", rec)
            return self.CONTINUE
        if outcome == "applied":
            lane.applied += 1
            self.stats["applied"] += 1
        elif outcome == "duplicate":
            lane.duplicates += 1
            self.stats["duplicates"] += 1
        return self.CONTINUE

    def _write(self, lane, journal, name, entry, base, bars, ledger, skips, status_text, ident, *, status_only):
        status = json.loads(status_text) if status_text is not None else None
        edge = entry["phase"] == "edge"
        args = (lane, journal, base, bars, ledger, skips, status_text, status, ident, status_only)
        if edge:
            # 與 Mac 其他帳本寫入同一做法：寫租約＋受保護帳本寫入紀錄。
            from .cli import _journaled, _shadow_write_lease
            owner = f"shadow-edge-apply:{name}"
            with _shadow_write_lease(owner, self.owner.root) as lease_id, \
                    _journaled(self.owner.root, (name,), owner, lease_id, "edge-apply", {"host": entry["host"]}):
                outcome, market = self._transaction(*args)
        else:
            outcome, market = self._transaction(*args)
        if outcome == "applied":
            if lane.replay is not None:
                if market is None:            # COT 來源換了：照 Pipeline 的做法整段重建並核對
                    lane.replay = None
                    lane.replay = Replay(journal, self.owner.incremental_bars,
                                         self.owner.incremental_bars_audit_every)
                    market = lane.replay.market
                else:
                    lane.replay.accept(market, ledger, status)
            elif lane.times is not None:
                if bars:
                    new = pd.DataFrame({"time": pd.to_datetime(pd.Series([t for t, _ in bars], dtype="int64"),
                                                               utc=True).dt.as_unit("ns")})
                    lane.times = pd.concat([lane.times, new], ignore_index=True)
                market = lane.times
            if edge:
                self.owner.record_targets(lane, status, market)
        return outcome

    @staticmethod
    def _transaction(lane, journal, base, bars, ledger, skips, status_text, status, ident, status_only):
        """一個寫交易：核對 identity 與行數，再寫入／判重複／停止。回傳 (結果, 推進後行情或 None)。"""
        market = None
        with journal.connect(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            if sp.identity(db) != ident:
                raise _Halt("config／策略雜湊與目標帳本不同")
            have = sp.counts(db)
            if have == base:
                if status_only:
                    if lane.replay is not None:
                        lane.replay.check_status(status)
                    if sp.status_text(db) != status_text:
                        sp.write_rows(db, [], [], [], status_text)
                    return "status", None
                try:
                    sp.check_continuity(base, ledger)
                except sp.ProtocolError as exc:
                    raise _Halt(f"接不上：{exc}") from None
                if lane.replay is not None and not lane.replay.cot_changed(status):
                    market = lane.replay.step(bars, ledger, status)
                sp.write_rows(db, bars, ledger, skips, status_text)
                return "applied", market
            if any(base[k] > have[k] for k in sp.COUNT_KEYS):
                raise _Halt(f"接不上：記錄的 base {base}，目標帳本 {have}")
            if status_only:
                return "duplicate", None
            after = sp.expected_after(base, bars, ledger, skips)
            if all(after[k] <= have[k] for k in sp.COUNT_KEYS) and sp.rows_match(db, base, bars, ledger, skips):
                return "duplicate", None
            raise _Halt(f"內容不同：記錄的 base {base} 起的行與目標帳本已有的不同")


class EdgeApplier:
    """`fx shadow run` 每輪呼叫 run_once(登記)；每個登記到的工作站一個 HostApplier。"""

    def __init__(self, root, data_dir, *, targets=None, verify=True, incremental_bars=False,
                 incremental_bars_audit_every=0, observer=None):
        self.root, self.data_dir = Path(root), Path(data_dir)
        self.targets = targets
        self.observer = observer                  # E3 匯總：每併入一組（edge 階段）收到 (config, status)
        self.verify = verify
        self.incremental_bars = incremental_bars
        self.incremental_bars_audit_every = incremental_bars_audit_every
        self.hosts: dict[str, HostApplier] = {}
        self._errors: dict[str, str] = {}
        self._target_errors: dict[str, str] = {}

    def record_targets(self, lane, status, market):
        """照 Pipeline._record_targets：失敗只記錄、不拋出。"""
        if self.observer is not None and status is not None and lane.config is not None:
            try:
                self.observer(lane.config, status)
            except Exception:                     # noqa: BLE001 — 匯總是次要輸出，不影響併帳
                pass
        if self.targets is None or status is None or market is None or lane.config is None:
            return
        try:
            self.targets.record(lane.config, status, market)
            self._target_errors.pop(lane.config.get("id"), None)
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            name = lane.config.get("id")
            if self._target_errors.get(name) != reason:
                print(f"{name}：目標持倉單未記錄（影子不受影響）：{reason}", file=sys.stderr, flush=True)
            self._target_errors[name] = reason

    def note_error(self, key, reason):
        if self._errors.get(key) != reason:
            print(f"工作站影子併帳（{key}）暫停：{reason}", file=sys.stderr, flush=True)
        self._errors[key] = reason

    def run_once(self, registry: dict):
        from ..operations.admission import AdmissionClosed
        by_host: dict[str, dict] = {}
        for name, entry in registry.items():
            by_host.setdefault(entry["host"], {})[name] = entry
        for host in list(self.hosts):
            if host not in by_host:
                self.hosts.pop(host)
        for host, entries in sorted(by_host.items()):
            try:
                if host not in self.hosts:
                    self.hosts[host] = HostApplier(self, host)
                self.hosts[host].run_once(entries)
                self._errors.pop(host, None)
            except AdmissionClosed:
                raise
            except Exception as exc:
                self.hosts.pop(host, None)            # 下一輪從游標重建
                reason = f"{type(exc).__name__}: {exc}"
                if self._errors.get(host) != reason:
                    print(f"工作站影子併帳（{host}）失敗：{reason}", file=sys.stderr, flush=True)
                self._errors[host] = reason


def verify_enabled(settings: dict) -> bool:
    value = (((settings or {}).get("shadow") or {}).get("edge") or {}).get("verify", True)
    if type(value) is not bool:
        raise ValueError("shadow.edge.verify 必須為布林值")
    return value


def snapshot_ledger(src: Path, dst: Path) -> Path:
    """sqlite backup API 一步做一致副本；副本 journal_mode 改 DELETE。"""
    from contextlib import closing
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    try:
        with sp.connect_ro(src) as source, closing(sqlite3.connect(tmp)) as copy:
            source.backup(copy)
            mode = copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
            if str(mode).lower() != "delete":
                raise RuntimeError(f"快照 journal_mode 改不成 DELETE（{mode}）")
            if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("快照 quick_check 不通過")
        with open(tmp, "rb") as stream:
            os.fsync(stream.fileno())
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(dst) + suffix).unlink(missing_ok=True)
    return dst


def published_for(ledger: Path) -> dict:
    """工作站發佈器的起點：base＝快照行數，identity 與狀態雜湊。"""
    import hashlib
    with sp.connect_ro(ledger) as db:
        db.execute("BEGIN")
        base, ident, status = sp.counts(db), sp.identity(db), sp.status_text(db)
    return {"v": 1, "base": base, "config_sha256": ident["config_sha256"],
            "strategy_sha256": ident["strategy_sha256"],
            "status_sha256": hashlib.sha256(status.encode("utf-8")).hexdigest(), "status_at": None}


def dump_published(published: dict) -> bytes:
    return (json.dumps(published, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def write_temp(data: bytes, directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return Path(tmp)
