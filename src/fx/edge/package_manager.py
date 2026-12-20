"""E3 工作站包管理器（設計：docs/工作站自治執行設計草案-2026-12-13.md §12.4）。

在執行器進程內跑（寄件匣只有執行器一個寫者），主循環每 edge.packages.every_s 秒呼叫一次 ``run_once``；
任何例外都吞掉、記在狀態裡，不讓執行器死。

檔案（都在 <edge root> 下）：
- secret/package_ed25519.pub：總台公鑰（32 位元組原始公鑰的 hex 一行）。讀不到 ⟹ 收件匣不處理，狀態報錯；
  已核驗過、已在生效中的包照常生效與產出目標單（它們在收件時已驗過簽，store 另有 sha256 核對）。
- packages/inbox/：``pkg-<v>.json``＋``.sig``＋``.ready``；``ctl-<名>.json``＋``.sig``＋``.ready``。只處理有
  .ready 的；處理完（接受或拒絕）三個檔移到 packages/processed/<UTC 時刻>-<名>.*。
- packages/store/pkg-<v>.json/.sig：核驗通過的包（退回時從這裡取，不必重傳）。
- packages/state.json（原子寫）：見 ``new_state``。active.json 是給人看的摘要（目前生效的包＋各條狀態）。
- live_targets/<pipeline>/targets.jsonl：本機目標單（格式同 fx.live.recorder；E4 網關讀這裡）。

狀態機（每條管道的閘門狀態 entry_state 交給 package_gate.derive_gated）：
  收件 ─驗簽、核驗─┬─ 不過 ⟹ rejected（留舊版）
                    └─ 通過 ⟹ 存 store、staged：每條記生效時刻 = 該條判定周期的下一根 K 線收盤
  每輪：牆鐘 ≥ 某條生效時刻 ⟹ entry_effective：
      新增（含退役中又被加回的 revived）：role=active、active_since=生效時刻；
      保留：沿用舊的 active_since；
      移除：role=retiring、active_since 沿用、retire_at=生效時刻；
  全部條目生效 ⟹ active（active_version 換新；打包端不再列的退役條目 retiring_dropped 此時移除）。
  退回控制單：驗簽、workstation、from == active_version、to 在 store ⟹ plan_transition(現版, to 版, strict=False)
      照同樣規則切回；受理時記 rolled_back，之後照樣 entry_effective…active。不過 ⟹ control_rejected。
  有版本正在生效中（staged 未全部生效）⟹ 新包與控制單一律拒收（寫明原因），總台等 active 後再送。

目標單：entry_state 裡的每條（退役已 done 的除外），影子帳本 status.as_of 或該條閘門狀態變了 ⟹ 在同一個讀交易
裡取 config、status、全部 K 線時刻，照 fx.live.recorder 對 native 的做法推導：
  as_of_bar, valid_until = recorder.decision_bars(K 線時刻, config.timeframe, config.start, 末根時刻 + 1 分鐘)
  seq = 本機 targets.jsonl 末份 seq + 1；recorded_at = 牆鐘；shadow_as_of = status.as_of
  book = package_gate.derive_gated(status.execution, config, entry_state, …)["book"]
n_decisions 為 0 不記；與末份 n_decisions 相同且 intent_sha256 相同不記；判定根倒退拒記。
所以 seq 與 recorded_at 以外的欄位只由帳本內容（＋該條閘門狀態）決定，總台可用同樣輸入重算比對。
退役條目的推導結果 done ⟹ 記下這一份後發 retired_done，之後不再產出。

E4 驗收演練（§13.3；drill- 演練條目，見 package.is_drill）：沒有影子帳本，不做上面的推導；目標單只來自簽名的
``drill_book`` 控制單（``_on_drill``：條目已生效、issued_at 比該管道上一份新且不超過 10 分鐘、品種相符、退役中只收
空目標），照包內 strategy_id 組成目標單寫進同一個 targets.jsonl。演練條目進退役 ⟹ 最後一份不是空的就自動補一份
空目標（網關清倉），然後 retired_done。state.json 的 drill 鍵記每條演練管道最近受理的控制單。

崩潰安全：
- 每一步在 state 的副本上改，整份原子寫入後才算數；要送進寄件匣的事件先排進 state.queue（與狀態變更同一次
  寫入），送出後才從 queue 移除 ⟹ 崩潰重發的是同一份位元組，總台以內容相同判重。
- 目標單先寫 targets.jsonl（fsync）再寫寄件匣，state.targets_sent 記已送到哪個 seq；重啟後把本機多出來的
  幾份原樣補送（同上，重複的內容相同）。targets.jsonl 檔尾半行先截掉再續寫，seq 從最後一份完整記錄接續。
- 收件匣：處理結果與「待搬走」標記（state.handled）同一次寫入，再搬檔、清標記；搬到一半崩潰 ⟹ 重啟只補搬，
  不會把同一份包當成「重送舊版本」再處理一次。

Windows：本模組 import 鏈不碰 fcntl（tests 有子進程檢查）。帶 pandas（package_time／package_gate／recorder），
所以只在 edge.packages.enabled 時由執行器載入。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import yaml

from . import ed25519
from . import package as pk
from . import shadow_protocol as sp
from .outbox import OutboxError, atomic_write_json, iso, parse_iso
from .package_gate import derive_gated
from .package_time import effective_at_iso
from ..live.recorder import decision_bars
from ..live.target_book import decode_book, encode_book

STATE_VERSION = 1
EVENT_KIND = "package_event"
TARGET_KIND = "target_book"
EVENTS = ("received", "rejected", "staged", "entry_effective", "active", "rolled_back", "retired_done",
          "control_rejected", "real_armed", "real_disarmed", "drill_book", "drill_rejected")
PKG_RE = re.compile(r"pkg-([1-9][0-9]{0,8})")
CTL_RE = re.compile(r"ctl-[A-Za-z0-9_-]{1,64}")
READY, JSON_SUFFIX, SIG_SUFFIX = ".ready", ".json", ".sig"
MAX_FILE_BYTES = 1 << 20
LEDGER = "ledger.sqlite3"
TARGETS_FILE = "targets.jsonl"
TAIL_BYTES = 1 << 20
RECENT_EVENTS = 30
M1_STEP = pd.Timedelta(minutes=1)
DRILL_MAX_AGE_S = 600          # 演練控制單簽發超過這麼久才到 ⟹ 拒收（傳輸卡住的舊單不該再下單）
DRILL_FUTURE_S = 120           # 簽發時刻比本機鐘快超過這麼多 ⟹ 拒收（時鐘不對）


class ManagerError(Exception):
    pass


def new_state(workstation: str | None) -> dict:
    """state.json 的初始內容。

    - active_version／active_package_sha256：目前生效的包（0／null = 還沒有）；
    - active_retiring：目前生效的包「實際的」退役列表（退回時 plan_transition 會補退役，與 store 裡那份包自己
      的 retiring 不同；核驗下一包的交接用這份）；
    - seen_versions：核驗通過過的版本（被拒的不算，修好後可用同一版本號重送）；
    - entry_state：pipeline → package.entry_state（閘門狀態）；retiring：pipeline → {"done", "done_at"}；
    - staged：生效中的版本（見 ``_stage``）或 null；
    - handled：收件匣裡已處理、待搬走的項目；targets_sent：pipeline → 已送進寄件匣的目標單 seq；
    - queue：待送進寄件匣的事件；recent_events：最近事件摘要（給狀態頁）；
    - real_arm（E4，舊檔沒有 ⟹ 視為空）：真倉帳號（字串）→ {"armed", "issued_at", "control_sha256", "at"}。
      只接受 issued_at 比該帳號上一份更晚的開啟／撤銷控制單（舊單重放無效）。
    """
    return {"v": STATE_VERSION, "workstation": workstation, "active_version": 0, "active_package_sha256": None,
            "active_retiring": [], "seen_versions": [], "entry_state": {}, "retiring": {}, "staged": None,
            "handled": {}, "targets_sent": {}, "queue": [], "recent_events": [], "updated_at": None,
            "real_arm": {}, "drill": {}}


OPTIONAL_STATE_KEYS = ("real_arm", "drill")    # E4 才加的鍵：E3 寫的 state.json 沒有，載入時補上


def _check_state(obj) -> dict:
    keys = set(new_state(None)) - set(OPTIONAL_STATE_KEYS)
    if not isinstance(obj, dict) or obj.get("v") != STATE_VERSION or not keys <= set(obj):
        raise ManagerError(f"state.json 格式不對（應為 v={STATE_VERSION}，含 {sorted(keys)}）")
    if not isinstance(obj.setdefault("real_arm", {}), dict):
        raise ManagerError("state.json 的 real_arm 不對")
    if not isinstance(obj.setdefault("drill", {}), dict):
        raise ManagerError("state.json 的 drill 不對")
    receipts = obj.get("completed_exits", {})
    if not isinstance(receipts, dict) or any(
            not isinstance(r, dict) or not isinstance(r.get("strategy_id"), str)
            or type(r.get("magic")) is not int for r in receipts.values()):
        raise ManagerError("state.json 的退役回執不對")
    if type(obj["active_version"]) is not int or obj["active_version"] < 0:
        raise ManagerError("state.json 的 active_version 不對")
    for p, s in obj["entry_state"].items():
        try:
            pk.validate_entry_state(s)
        except pk.PackageError as exc:
            raise ManagerError(f"state.json 管道 {p} 的閘門狀態不對：{exc}") from None
    return obj


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_limited(path: Path) -> bytes | None:
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(data) > MAX_FILE_BYTES:
        raise ManagerError(f"{path.name} 超過 {MAX_FILE_BYTES} 位元組")
    return data


def _fsync_dir(d: Path):
    if os.name == "nt":                 # Windows 不能對目錄 fsync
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


def _atomic_bytes(path: Path, data: bytes, *, retries: int = 20):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    for i in range(retries):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:          # Windows：目標正被別人讀
            if i == retries - 1:
                raise
            time.sleep(0.05)
    _fsync_dir(path.parent)


def read_pubkey(path: Path) -> bytes:
    """公鑰檔：32 位元組原始公鑰的 hex 文字一行。不合格拋 ManagerError。"""
    try:
        text = Path(path).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        raise ManagerError(f"沒有總台公鑰 {path}，包管理器不處理任何包") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ManagerError(f"總台公鑰 {path} 讀不了：{exc}") from None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", text):
        raise ManagerError(f"總台公鑰 {path} 應為 64 個十六進位字元（32 位元組）")
    return bytes.fromhex(text)


def read_reserved_magics(path: Path) -> tuple:
    """config/live_routing.yaml 的 probe.magics（探測用，策略不得使用）。檔案缺或格式不對拋 ManagerError。"""
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raise ManagerError(f"缺 {path}（探測用 magic），無法核對 magic，不收包") from None
    except (OSError, yaml.YAMLError) as exc:
        raise ManagerError(f"{path} 讀不了：{exc}") from None
    magics = ((doc.get("probe") or {}) if isinstance(doc, dict) else {}).get("magics")
    if not isinstance(magics, list) or not all(isinstance(m, int) and not isinstance(m, bool) and m > 0
                                               for m in magics):
        raise ManagerError(f"{path} 的 probe.magics 必須是正整數列表")
    return tuple(magics)


def ledger_inputs(ledger: Path, *, with_text: bool = False) -> tuple:
    """同一個讀交易取 (config, status, 全部 K 線時刻 ns)。總台重算用同一份輸入。with_text ⟹ 再附 status 原文。"""
    with sp.connect_ro(ledger) as db:
        db.execute("BEGIN")
        cfg_text, status_text = db.execute("SELECT config, status FROM pipeline WHERE id = 1").fetchone()
        times = [t for (t,) in db.execute("SELECT time FROM bars ORDER BY time")]
    out = (json.loads(cfg_text), json.loads(status_text), times)
    return (*out, status_text) if with_text else out


def target_inputs(config: dict, times: list) -> tuple:
    """(as_of_bar, valid_until)：與 TargetRecorder.record 同一口徑（行情 = 帳本全部 K 線的時刻）。"""
    market = pd.Series(pd.to_datetime(pd.Series(times, dtype="int64"), utc=True))
    end = pd.Timestamp(market.iloc[-1]) + M1_STEP
    return decision_bars(market, config["timeframe"], config["start"], end)


def derive_book(config: dict, status: dict, times: list, entry_state: dict, *, seq: int, recorded_at):
    """由帳本內容＋閘門狀態推導一份目標單（總台重算核對可直接用）。沒有判定 ⟹ None。

    回 derive_gated 的結果 ``{"book", "done", "effective", "dropped"}``。"""
    execution = status.get("execution")
    if not isinstance(execution, dict) or not times or not execution.get("n_decisions"):
        return None
    as_of_bar, valid_until = target_inputs(config, times)
    if as_of_bar is None:
        raise ManagerError("影子已有判定但在行情中找不到判定根")
    return derive_gated(execution, config, entry_state, seq=seq, as_of_bar=as_of_bar, valid_until=valid_until,
                        recorded_at=recorded_at, shadow_as_of=status.get("as_of"))


# ── 本機目標單檔 ────────────────────────────────────────
def load_last_book(path: Path) -> dict | None:
    """最後一份完整目標單（已校驗）；檔尾半行截掉（同 TargetRecorder._load_last）。"""
    if not path.exists():
        return None
    with path.open("r+b") as stream:
        size = stream.seek(0, os.SEEK_END)
        if size == 0:
            return None
        offset = max(0, size - TAIL_BYTES)
        stream.seek(offset)
        data = stream.read()
        if not data.endswith(b"\n"):
            cut = data.rfind(b"\n")
            if cut < 0 and offset > 0:
                raise ManagerError(f"{path} 檔尾超過 {TAIL_BYTES} 位元組沒有換行，拒絕自動截斷")
            keep = offset + cut + 1 if cut >= 0 else offset
            stream.truncate(keep)
            stream.flush()
            os.fsync(stream.fileno())
            data = data[:cut + 1] if cut >= 0 else b""
        lines = data.splitlines()
        if not lines:
            return None
        return decode_book(lines[-1].decode("utf-8"))


def append_line(path: Path, line: str):
    """單次 append + fsync（Windows 用二進位模式，換行不被改成 CRLF）。"""
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        _fsync_dir(path.parent)
    payload = (line + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    try:
        written = os.write(fd, payload)
        if written != len(payload):
            raise OSError(f"目標單只寫入 {written}/{len(payload)} 位元組")
        os.fsync(fd)
    finally:
        os.close(fd)


class PackageManager:
    def __init__(self, root: Path, outbox, *, workstation: str | None, project_root: Path | None = None,
                 now=time.time, deps_sha256=None, symbols: dict | None = None, routing_file: Path | None = None):
        """root：edge 根目錄；outbox：執行器的寄件匣（寫者）；workstation：本機工作站 id（edge.workstation）。

        deps_sha256：回傳本機引擎指紋的函式（省略 ⟹ fx.stratgen.freeze.deps_sha256()["combined"]）；
        symbols：品種表（省略時由採集目錄補上設定未列的品種）；routing_file：省略 ⟹ <project_root>/config/live_routing.yaml。
        建構不拋例外：state.json 壞了、store 對不上 ⟹ self.fatal，之後每輪什麼都不做、只報錯。"""
        from ..data import config as data_config
        self.root = Path(root)
        self.dir = self.root / "packages"
        self.inbox, self.processed, self.store = self.dir / "inbox", self.dir / "processed", self.dir / "store"
        self.state_path, self.active_path = self.dir / "state.json", self.dir / "active.json"
        self.pubkey_path = self.root / "secret" / "package_ed25519.pub"
        self.shadow_dir, self.targets_dir = self.root / "shadow", self.root / "live_targets"
        self.outbox, self.now = outbox, now
        self.workstation = workstation
        self._deps = deps_sha256
        self._symbols = symbols
        project_root = Path(project_root) if project_root is not None else data_config.ROOT
        self.routing_file = Path(routing_file) if routing_file is not None else (
            project_root / "config" / "live_routing.yaml")
        self.fatal: str | None = None
        self.inbox_error: str | None = None
        self.step_errors: dict[str, str] = {}
        self.pipeline_errors: dict[str, str] = {}
        self.runs, self.last_run_at = 0, None
        self._manifests: dict[int, dict] = {}
        self._last_key: dict[str, tuple] = {}
        self._last_book: dict[str, dict | None] = {}
        self._active_written = None
        self.route_lock = threading.RLock()
        self.state = new_state(workstation)
        try:
            self._load()
        except (ManagerError, OSError, ValueError, pk.PackageError) as exc:
            self.fatal = f"{exc}"

    # ── 狀態 ──────────────────────────────────────────────
    def _load(self):
        if not self.state_path.exists():
            return
        try:
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ManagerError(f"state.json 讀不了：{exc}（不覆蓋，請人工核對）") from None
        st = _check_state(st)
        if self.workstation is not None and st["workstation"] not in (None, self.workstation):
            raise ManagerError(f"state.json 屬於工作站 {st['workstation']}，本機設定是 {self.workstation}")
        if st["active_version"]:
            self._manifest(st["active_version"], st["active_package_sha256"])
        if st["staged"]:
            self._manifest(st["staged"]["version"], st["staged"]["package_sha256"])
        self.state = st

    def _save(self, st: dict):
        st["updated_at"] = iso(self.now())
        # EdgeGateway holds this same lock from route selection through CID delivery.
        # Keep inbox I/O, signing checks and shadow reads outside this critical section.
        with self.route_lock:
            atomic_write_json(self.state_path, st)
            self.state = st
        self._write_active()

    def _write_active(self):
        st = self.state
        view = {"active_version": st["active_version"], "active_package_sha256": st["active_package_sha256"],
                "entry_state": st["entry_state"], "retiring": st["retiring"], "staged": st["staged"],
                "active_retiring": st["active_retiring"]}
        if view == self._active_written:
            return
        manifest = self._manifests.get(st["active_version"]) if st["active_version"] else None
        try:
            atomic_write_json(self.active_path, {**copy.deepcopy(view), "manifest": manifest})
            self._active_written = copy.deepcopy(view)
        except OSError:
            pass                                   # 只是給人看的摘要

    def _manifest(self, version: int, sha: str | None, key: bytes | None = None) -> dict:
        """store 裡的包：sha256 必須對得上；給了 key 就再驗一次簽。"""
        if version in self._manifests and key is None:
            return self._manifests[version]
        data = _read_limited(self.store / f"pkg-{version}{JSON_SUFFIX}")
        if data is None:
            raise ManagerError(f"store 裡沒有版本 {version} 的包")
        if sha is not None and _sha(data) != sha:
            raise ManagerError(f"store 裡版本 {version} 的包與記錄的 sha256 不同")
        if key is not None:
            sig = _read_limited(self.store / f"pkg-{version}{SIG_SUFFIX}")
            if sig is None:
                raise ManagerError(f"store 裡版本 {version} 缺簽名")
            m = pk.verify_signed(key, data, sig)
        else:
            m = pk.validate_manifest(json.loads(data.decode("utf-8")))
        if m["version"] != version:
            raise ManagerError(f"store 裡 pkg-{version} 的 version 是 {m['version']}")
        self._manifests[version] = m
        return m

    def _effective_active(self, st: dict) -> dict | None:
        if not st["active_version"]:
            return None
        m = dict(self._manifest(st["active_version"], st["active_package_sha256"]))
        m["retiring"] = copy.deepcopy(st["active_retiring"])
        return m

    def _event(self, st: dict, event: str, *, version: int, sha: str | None, reasons=(), pipeline=None,
               detail=None):
        assert event in EVENTS
        at = iso(self.now())
        body = {"v": 1, "workstation": self.workstation, "event": event, "version": int(version),
                "package_sha256": sha, "at": at, "reasons": list(reasons), "pipeline": pipeline,
                "detail": detail or {}}
        st["queue"].append({"kind": EVENT_KIND, "path": str(int(version)), "body": pk.canonical(body).decode("utf-8")})
        st["recent_events"] = (st["recent_events"] + [{"event": event, "version": int(version), "at": at,
                                                       "pipeline": pipeline, "reasons": list(reasons)[:5]}]
                               )[-RECENT_EVENTS:]

    # ── 本機資訊 ──────────────────────────────────────────
    def _local_deps(self) -> str:
        if self._deps is not None:
            return self._deps()
        from ..stratgen.freeze import deps_sha256
        return deps_sha256()["combined"]

    def _session(self, symbol: str) -> dict:
        if self._symbols is None:
            from ..bridge.collection import merged_symbols
            from ..data import config as data_config
            syms = merged_symbols(data_config.symbols())
        else:
            syms = self._symbols
        spec = syms.get(symbol) if isinstance(syms, dict) else None
        session = spec.get("session") if isinstance(spec, dict) else None
        if not isinstance(session, dict):
            raise pk.PackageError(f"config/symbols.yaml 沒有 {symbol} 的交易時段（session），算不出生效時刻")
        return session

    def _ledger(self, pipeline: str) -> Path:
        return self.shadow_dir / pipeline / LEDGER

    def _pipeline_configs(self, pipelines) -> dict:
        out = {}
        for p in sorted(set(pipelines)):
            if not isinstance(p, str) or not pk.PIPELINE_RE.fullmatch(p):
                continue
            path = self._ledger(p)
            if not path.is_file():
                continue
            try:
                with sp.connect_ro(path) as db:
                    row = db.execute("SELECT config FROM pipeline WHERE id = 1").fetchone()
                out[p] = json.loads(row[0])
            except (sqlite3.Error, ValueError, TypeError, OSError):
                continue
        return out

    # ── 一輪 ──────────────────────────────────────────────
    def run_once(self) -> dict:
        """跑一輪；不拋例外。"""
        self.runs += 1
        try:
            self.last_run_at = iso(self.now())
        except Exception:  # noqa: BLE001
            pass
        if self.fatal:
            return self.summary()
        for name, fn in (("flush", self._flush), ("inbox", self._process_inbox), ("effective", self._advance),
                         ("targets", self._produce_targets), ("flush_end", self._flush)):
            try:
                fn()
                self.step_errors.pop(name, None)
            except Exception as exc:  # noqa: BLE001 - 包管理器不許讓執行器死
                self.step_errors[name] = f"{type(exc).__name__}: {exc}"
        return self.summary()

    # ── 寄件匣 ────────────────────────────────────────────
    def _flush(self):
        queue = self.state["queue"]
        sent = 0
        try:
            for item in queue:
                self.outbox.append(item["kind"], item["path"], item["body"].encode("utf-8"), self.now())
                sent += 1
        finally:
            if sent:
                st = copy.deepcopy(self.state)
                st["queue"] = st["queue"][sent:]
                self._save(st)
        self._resend_targets()

    def _resend_targets(self):
        """本機 targets.jsonl 比 targets_sent 多出的幾份原樣補送（崩潰在「寫了本機、沒寫寄件匣」之間）。"""
        for p in sorted(set(self.state["targets_sent"]) | set(self.state["entry_state"])):
            self._send_pending(p)

    def _send_pending(self, p: str, *, last_line: bytes | None = None):
        """把本機 seq 在 (targets_sent, 末份] 的目標單依序送進寄件匣。剛寫的那份正好是下一份 ⟹ 直接送，不重讀檔。"""
        last = self._last(p)
        done = self.state["targets_sent"].get(p, 0)
        if last is None or last["seq"] <= done:
            return
        if last_line is not None and last["seq"] == done + 1:
            pending = [last_line]
        else:
            pending = [raw for raw in self._targets_path(p).read_bytes().split(b"\n")[:-1]   # 只取完整行
                       if json.loads(raw)["seq"] > done]
        new_sent = done
        try:
            for raw in pending:
                self.outbox.append(TARGET_KIND, p, raw, self.now())
                new_sent = json.loads(raw)["seq"]
        except (OutboxError, OSError) as exc:
            self.pipeline_errors[p] = f"目標單送寄件匣失敗（下一輪補送）：{exc}"
        finally:
            if new_sent != done:
                st = copy.deepcopy(self.state)
                st["targets_sent"][p] = new_sent
                self._save(st)

    # ── 收件匣 ────────────────────────────────────────────
    def _process_inbox(self):
        for stem in list(self.state["handled"]):            # 上次搬到一半
            self._finish_move(stem)
        try:
            if not self.workstation:
                raise ManagerError("沒有設定本機工作站 id（edge.workstation），不收包")
            key = read_pubkey(self.pubkey_path)
        except ManagerError as exc:
            self.inbox_error = str(exc)
            return
        self.inbox_error = None
        if not self.inbox.is_dir():
            return
        items = []
        for f in self.inbox.iterdir():
            if not f.name.endswith(READY):
                continue
            stem = f.name[:-len(READY)]
            if PKG_RE.fullmatch(stem) or CTL_RE.fullmatch(stem):
                try:
                    items.append((f.stat().st_mtime, stem))
                except OSError:
                    continue
        for _, stem in sorted(items):
            self._handle_item(stem, key)

    def _handle_item(self, stem: str, key: bytes):
        try:
            data = _read_limited(self.inbox / f"{stem}{JSON_SUFFIX}")
            sig = _read_limited(self.inbox / f"{stem}{SIG_SUFFIX}")
            problem = None
        except (ManagerError, OSError) as exc:
            data = sig = None
            problem = str(exc)
        sha = _sha(data) if data is not None else None
        st = copy.deepcopy(self.state)
        if stem.startswith("pkg-"):
            self._on_package(st, stem, data, sig, sha, key, problem)
        else:
            self._on_control(st, stem, data, sig, sha, key, problem)
        dest = datetime.fromtimestamp(self.now(), timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-{stem}"
        st["handled"][stem] = {"sha256": sha, "dest": dest}
        self._save(st)
        self._finish_move(stem)

    def _finish_move(self, stem: str):
        dest = self.state["handled"][stem]["dest"]
        self.processed.mkdir(parents=True, exist_ok=True)
        for suffix in (JSON_SUFFIX, SIG_SUFFIX, READY):          # .ready 最後搬
            src = self.inbox / f"{stem}{suffix}"
            if src.exists():
                os.replace(src, self.processed / f"{dest}{suffix}")
        st = copy.deepcopy(self.state)
        st["handled"].pop(stem, None)
        self._save(st)

    def _on_package(self, st, stem, data, sig, sha, key, problem):
        fver = int(PKG_RE.fullmatch(stem).group(1))
        self._event(st, "received", version=fver, sha=sha,
                    detail={"file": stem, "bytes": None if data is None else len(data)})
        reasons, m = [], None
        if problem:
            reasons.append(problem)
        elif data is None or sig is None:
            reasons.append("收件匣缺 .json 或 .sig")
        else:
            try:
                m = pk.verify_signed(key, data, sig)
            except pk.PackageError as exc:
                reasons.extend(exc.reasons)
        if m is not None:
            if m["version"] != fver:
                reasons.append(f"檔名的版本 {fver} 與包內 version {m['version']} 不同")
            if st["staged"]:
                reasons.append(f"版本 {st['staged']['version']} 正在生效中，等它全部生效（active）後再送")
            try:
                reserved = read_reserved_magics(self.routing_file)
            except ManagerError as exc:
                reasons.append(str(exc))
                reserved = ()
            pipes = [e["pipeline"] for e in m["entries"]] + [r["pipeline"] for r in m["retiring"]]
            reasons.extend(pk.check_against_local(
                m, local_deps_sha256=self._local_deps(), active_version=st["active_version"],
                pipeline_configs=self._pipeline_configs(pipes), workstation_id=self.workstation,
                active_manifest=self._effective_active(st), seen_versions=st["seen_versions"],
                reserved_magics=reserved))
        staged = None
        if not reasons:
            try:
                plan = pk.plan_transition(self._effective_active(st), m, strict=True)
                staged = self._stage(st, m, sha, plan, kind="package")
            except (pk.PackageError, ValueError) as exc:
                reasons.extend(exc.reasons if isinstance(exc, pk.PackageError) else [str(exc)])
        if reasons:
            self._event(st, "rejected", version=m["version"] if m else fver, sha=sha, reasons=reasons,
                        detail={"file": stem, "active_version": st["active_version"]})
            return
        _atomic_bytes(self.store / f"pkg-{m['version']}{SIG_SUFFIX}", bytes(sig))
        _atomic_bytes(self.store / f"pkg-{m['version']}{JSON_SUFFIX}", bytes(data))
        self._manifests[m["version"]] = m
        st["seen_versions"] = sorted(set(st["seen_versions"]) | {m["version"]})
        st["staged"] = staged
        self._event(st, "staged", version=m["version"], sha=sha, detail=self._staged_detail(staged))

    def _on_arm(self, st, stem, c, sha):
        """真倉開啟／撤銷（E4）：已驗簽。workstation 必須是本機；issued_at 必須晚於該帳號上一份（防重放）。"""
        reasons = []
        if c["workstation"] != self.workstation:
            reasons.append(f"控制單是給工作站 {c['workstation']} 的，本機是 {self.workstation}")
        login = str(c["login"])
        prev = st["real_arm"].get(login)
        if prev is not None:
            last = pk.parse_utc(prev.get("issued_at"))
            if last is not None and pk.parse_utc(c["issued_at"]) <= last:
                reasons.append(f"控制單簽發時刻 {c['issued_at']} 不晚於帳號 {login} 上一份（{prev.get('issued_at')}），"
                               "疑為重放的舊單")
        if reasons:
            self._event(st, "control_rejected", version=st["active_version"], sha=sha, reasons=reasons,
                        detail={"file": stem, "control": c, "active_version": st["active_version"]})
            return
        arm = c["action"] == "arm_real"
        st["real_arm"][login] = {"armed": arm, "issued_at": c["issued_at"], "control_sha256": sha,
                                 "at": iso(self.now()), "file": stem}
        self._event(st, "real_armed" if arm else "real_disarmed", version=st["active_version"], sha=sha,
                    detail={"login": c["login"], "issued_at": c["issued_at"], "file": stem})

    def _on_control(self, st, stem, data, sig, sha, key, problem):
        reasons, c, target, plan = [], None, None, None
        if problem:
            reasons.append(problem)
        elif data is None or sig is None:
            reasons.append("收件匣缺 .json 或 .sig")
        else:
            try:
                c = pk.verify_control(key, data, sig)
            except pk.PackageError as exc:
                reasons.extend(exc.reasons)
        if c is not None and c["action"] in pk.ARM_ACTIONS:
            return self._on_arm(st, stem, c, sha)
        if c is not None and c["action"] in pk.DRILL_ACTIONS:
            return self._on_drill(st, stem, c, sha)
        if c is not None:
            if c["workstation"] != self.workstation:
                reasons.append(f"控制單是給工作站 {c['workstation']} 的，本機是 {self.workstation}")
            if st["staged"]:
                reasons.append(f"版本 {st['staged']['version']} 正在生效中，等它全部生效（active）後再退回")
            if c["from"] != st["active_version"]:
                reasons.append(f"控制單 from={c['from']} 不等於本機目前生效版本 {st['active_version']}")
            try:
                target = self._manifest(c["to"], None, key=key)
            except (ManagerError, pk.PackageError, OSError, ValueError) as exc:
                reasons.append(f"退回目標版本 {c['to']} 不在本機保存的包裡或已損壞：{exc}")
            if target is not None:
                reasons.extend(self._check_rollback_target(target))
        staged = None
        if not reasons:
            try:
                plan = pk.plan_transition(self._effective_active(st), target, strict=False)
                tsha = _sha(_read_limited(self.store / f"pkg-{c['to']}{JSON_SUFFIX}"))
                staged = self._stage(st, target, tsha, plan, kind="rollback")
            except (pk.PackageError, ValueError) as exc:
                reasons.extend(exc.reasons if isinstance(exc, pk.PackageError) else [str(exc)])
        if reasons:
            self._event(st, "control_rejected", version=c["to"] if c else 0, sha=sha, reasons=reasons,
                        detail={"file": stem, "control": c, "active_version": st["active_version"]})
            return
        st["staged"] = staged
        self._event(st, "rolled_back", version=c["to"], sha=staged["package_sha256"],
                    detail={"from": c["from"], "to": c["to"], "control_sha256": sha, "file": stem,
                            **self._staged_detail(staged)})

    def _on_drill(self, st, stem, c, sha):
        """E4 驗收演練目標（已驗簽）：只給生效中的 drill- 演練條目；退役中只收空目標（清倉）。

        目標單照包內條目的 strategy_id／指紋組成（fx.live.drill.build_book），seq 接本機 targets.jsonl，
        判定根 = 現在（分鐘）且嚴格遞增，有效到 判定根 + valid_s。寫進本機目標檔後由下一次 flush 補送寄件匣
        （與影子推導的目標單同一條路），網關照包的路由與風控執行。"""
        from ..live.drill import build_book
        from ..live.target_book import TargetBookError
        p = c["pipeline"]
        reasons = []
        if c["workstation"] != self.workstation:
            reasons.append(f"控制單是給工作站 {c['workstation']} 的，本機是 {self.workstation}")
        es = st["entry_state"].get(p)
        entry = self.routing_entries().get(p)
        flat = not c["positions"] and not c["pending"]
        if es is None or entry is None:
            reasons.append(f"演練管道 {p} 不是已生效的策略包條目（等它的條目生效後再送）")
        elif es["role"] == "retiring":
            if (st["retiring"].get(p) or {}).get("done"):
                reasons.append(f"演練管道 {p} 已退役完畢")
            elif not flat:
                reasons.append(f"演練管道 {p} 退役中：只收空目標（清倉）")
        issued = pk.parse_utc(c["issued_at"]).timestamp()
        now = self.now()
        prev = (st["drill"].get(p) or {}).get("issued_at")
        last_issued = pk.parse_utc(prev)
        if last_issued is not None and issued <= last_issued.timestamp():
            reasons.append(f"控制單簽發時刻 {c['issued_at']} 不晚於該管道上一份（{prev}），疑為重放的舊單")
        if now - issued > DRILL_MAX_AGE_S:
            reasons.append(f"控制單簽發已超過 {DRILL_MAX_AGE_S} 秒（{c['issued_at']}），過期不收")
        elif issued - now > DRILL_FUTURE_S:
            reasons.append(f"控制單簽發時刻 {c['issued_at']} 比本機時鐘晚太多")
        book = None
        if not reasons:
            bad_sym = sorted({x.get("symbol") for x in c["positions"] + c["pending"]} - {entry["symbol"]})
            if bad_sym:
                reasons.append(f"演練目標的品種 {bad_sym} 與條目 {entry['symbol']} 不同")
        if not reasons:
            last = self._last(p)
            ts = pd.Timestamp(now, unit="s", tz="UTC")
            as_of = ts.floor("min")
            if last is not None and as_of <= pd.Timestamp(last["as_of_bar"]):
                as_of = pd.Timestamp(last["as_of_bar"]) + M1_STEP
            try:
                book = build_book(p, 1 if last is None else last["seq"] + 1, as_of,
                                  as_of + pd.Timedelta(seconds=c["valid_s"]), c["positions"], c["pending"],
                                  recorded_at=ts, strategy_id=entry["strategy_id"],
                                  fingerprint={"code_sha256": entry["code_sha256"],
                                               "sheet_sha256": entry["sheet_sha256"]})
                line = encode_book(book)
            except (TargetBookError, ValueError, TypeError, KeyError) as exc:
                reasons.append(f"演練目標不是合格的目標單：{str(exc)[:300]}")
        if reasons:
            # 被拒的也記一筆（只記在 rejected 底下；受理時刻 issued_at 不動 ⟹ 防重放的基準不變），總台據此判斷結果
            st["drill"].setdefault(p, {})["rejected"] = {"issued_at": c["issued_at"], "reasons": reasons[:5],
                                                         "file": stem, "at": iso(now)}
            self._event(st, "drill_rejected", version=st["active_version"], sha=sha, reasons=reasons, pipeline=p,
                        detail={"file": stem, "issued_at": c["issued_at"]})
            return
        try:
            append_line(self._targets_path(p), line)
        except BaseException:
            self._last_book.pop(p, None)
            raise
        self._last_book[p] = book                       # 寄件匣由這一輪的 flush_end 補送（_resend_targets）
        st["drill"][p] = {**(st["drill"].get(p) or {}), "issued_at": c["issued_at"], "control_sha256": sha,
                          "at": iso(now), "file": stem, "seq": book["seq"]}
        self._event(st, "drill_book", version=st["active_version"], sha=sha, pipeline=p,
                    detail={"file": stem, "issued_at": c["issued_at"], "seq": book["seq"],
                            "as_of_bar": book["as_of_bar"], "valid_until": book["valid_until"],
                            "positions": len(c["positions"]), "pending": len(c["pending"])})

    def _drill_retire(self, p: str):
        """退役中的演練條目：最後一份目標不是空的 ⟹ 自動補一份空目標（清倉；退役由簽名的包觸發）；空了 ⟹ 退役完畢。"""
        from ..live.drill import build_book
        es = self.state["entry_state"][p]
        if es["role"] != "retiring" or (self.state["retiring"].get(p) or {}).get("done"):
            return
        last = self._last(p)
        if last is not None and (last.get("positions") or last.get("pending")):
            entry = self.routing_entries().get(p)
            if entry is None:
                raise ManagerError(f"演練管道 {p} 找不到條目，無法自動清倉")
            ts = pd.Timestamp(self.now(), unit="s", tz="UTC")
            as_of = max(ts.floor("min"), pd.Timestamp(last["as_of_bar"]) + M1_STEP)
            book = build_book(p, last["seq"] + 1, as_of, as_of + pd.Timedelta(hours=2), [], [], recorded_at=ts,
                              strategy_id=entry["strategy_id"],
                              fingerprint={"code_sha256": entry["code_sha256"], "sheet_sha256": entry["sheet_sha256"]})
            line = encode_book(book)
            try:
                append_line(self._targets_path(p), line)
            except BaseException:
                self._last_book.pop(p, None)
                raise
            self._last_book[p] = book
            self._send_pending(p, last_line=line.encode("utf-8"))
            last = book
        st = copy.deepcopy(self.state)
        st["retiring"][p] = {**(st["retiring"].get(p) or {}), "done": True, "done_at": iso(self.now())}
        version = st["staged"]["version"] if st["staged"] else st["active_version"]
        self._event(st, "retired_done", version=version, sha=None, pipeline=p,
                    detail={"as_of_bar": None if last is None else last["as_of_bar"],
                            "seq": None if last is None else last["seq"], "entry_state": es, "drill": True})
        self._save(st)

    def _check_rollback_target(self, m: dict) -> list[str]:
        """退回目標的本機核驗：引擎指紋、管道存在且帳本 config 一致、保留 magic。"""
        reasons = []
        try:
            pk.validate_manifest(m, reserved_magics=read_reserved_magics(self.routing_file))
        except pk.PackageError as exc:
            reasons.extend(exc.reasons)
        except ManagerError as exc:
            reasons.append(str(exc))
        if m["workstation"] != self.workstation:
            reasons.append(f"退回目標版本是給工作站 {m['workstation']} 的")
        if m["engine_deps_sha256"] != self._local_deps():
            reasons.append("退回目標版本的 engine_deps_sha256 與本機成交引擎指紋不同")
        configs = self._pipeline_configs([e["pipeline"] for e in m["entries"]])
        for e in m["entries"]:
            if pk.is_drill(e["pipeline"]):
                continue                                       # 演練條目沒有影子帳本
            cfg = configs.get(e["pipeline"])
            if cfg is None:
                reasons.append(f"管道 {e['pipeline']} 在本機不存在")
                continue
            for ek, ck in pk.CONFIG_MATCH:
                if cfg.get(ck) != e[ek]:
                    reasons.append(f"管道 {e['pipeline']} 的 {ek} 與本機帳本不同")
        return reasons

    def _stage(self, st: dict, m: dict, sha: str, plan: dict, *, kind: str) -> dict:
        """每條的生效時刻 = staged_at 之後該條判定周期的下一根 K 線收盤（package_time.effective_at）。"""
        staged_at = iso(self.now())
        old = self._effective_active(st)
        new_e = {e["pipeline"]: e for e in m["entries"]}
        old_e = {} if old is None else {e["pipeline"]: e for e in old["entries"]}
        entries = {}
        for change, pipes, src in (("added", plan["added"], new_e), ("kept", plan["kept"], new_e),
                                   ("removed", plan["removed"], old_e)):
            for p in pipes:
                e = src[p]
                ch = "revived" if change == "added" and p in plan["revived"] else change
                eff = effective_at_iso(staged_at, e["timeframe"], self._session(e["symbol"]))
                entries[p] = {"change": ch, "effective_at": eff, "timeframe": e["timeframe"],
                              "symbol": e["symbol"], "effective": False}
        return {"version": m["version"], "package_sha256": sha, "kind": kind, "from_version": st["active_version"],
                "staged_at": staged_at, "entries": entries, "retiring": plan["retiring"],
                "retiring_dropped": plan["retiring_dropped"]}

    @staticmethod
    def _staged_detail(staged: dict) -> dict:
        return {"kind": staged["kind"], "from_version": staged["from_version"], "staged_at": staged["staged_at"],
                "entries": {p: {k: v for k, v in e.items() if k != "effective"}
                            for p, e in sorted(staged["entries"].items())},
                "retiring": staged["retiring"], "retiring_dropped": staged["retiring_dropped"]}

    # ── 生效 ──────────────────────────────────────────────
    def _advance(self):
        if not self.state["staged"]:
            return
        st = copy.deepcopy(self.state)
        staged = st["staged"]
        now = self.now()
        changed = False
        for p, info in sorted(staged["entries"].items(), key=lambda kv: (kv[1]["effective_at"], kv[0])):
            if info["effective"] or now < parse_iso(info["effective_at"]):
                continue
            self._apply_entry(st, p, info, staged["version"])
            info["effective"] = True
            changed = True
            self._event(st, "entry_effective", version=staged["version"], sha=staged["package_sha256"],
                        pipeline=p, detail={"change": info["change"], "effective_at": info["effective_at"],
                                            "entry_state": st["entry_state"].get(p), "kind": staged["kind"]})
        if all(e["effective"] for e in staged["entries"].values()):
            for p in staged["retiring_dropped"]:
                # A gateway can miss the whole interval between retired_done
                # and package replacement. Keep the confirmed exit, never a
                # grant to open. Omission alone is not proof of retirement.
                if (st["retiring"].get(p) or {}).get("done"):
                    prior = self._entry_from_store(p, exclude=staged["version"])
                    if prior and pk.ENTRY_LIMIT_KEYS.intersection(prior):
                        st.setdefault("completed_exits", {})[p] = {
                            k: prior[k] for k in ("strategy_id", "magic")}
                st["entry_state"].pop(p, None)
                st["retiring"].pop(p, None)
            prev = st["active_version"]
            st["active_version"] = staged["version"]
            st["active_package_sha256"] = staged["package_sha256"]
            st["active_retiring"] = staged["retiring"]
            st["staged"] = None
            changed = True
            self._event(st, "active", version=staged["version"], sha=staged["package_sha256"],
                        detail={"from_version": prev, "kind": staged["kind"],
                                "entry_state": copy.deepcopy(st["entry_state"]),
                                "retiring": copy.deepcopy(st["retiring"]),
                                "retiring_dropped": staged["retiring_dropped"]})
        if changed:
            self._save(st)

    @staticmethod
    def _apply_entry(st: dict, p: str, info: dict, version: int):
        es, eff, ch = st["entry_state"], info["effective_at"], info["change"]
        cur = es.get(p)
        if ch in ("added", "revived"):
            st.get("completed_exits", {}).pop(p, None)
            es[p] = pk.entry_state("active", eff)
            st["retiring"].pop(p, None)
        elif ch == "kept":
            if cur is None or cur["role"] != "active":         # 防禦：照理保留的條目一定是 active
                es[p] = pk.entry_state("active", eff)
                st["retiring"].pop(p, None)
        elif ch == "removed":
            if cur is not None and cur["role"] == "retiring":
                return
            since = eff if cur is None else cur["active_since"]
            es[p] = pk.entry_state("retiring", since, eff)
            st["retiring"][p] = {"done": False, "done_at": None, "since_version": version,
                                 "source_version": st["active_version"],
                                 "source_sha256": st["active_package_sha256"]}

    # ── 目標單 ────────────────────────────────────────────
    def _targets_path(self, p: str) -> Path:
        return self.targets_dir / p / TARGETS_FILE

    def _last(self, p: str) -> dict | None:
        if p not in self._last_book:
            self._last_book[p] = load_last_book(self._targets_path(p))
        return self._last_book[p]

    def _producing(self) -> list[str]:
        st = self.state
        return [p for p, s in sorted(st["entry_state"].items())
                if not (s["role"] == "retiring" and (st["retiring"].get(p) or {}).get("done"))]

    def _produce_targets(self):
        for p in list(self.pipeline_errors):
            if p not in self.state["entry_state"]:
                self.pipeline_errors.pop(p)
        for p in self._producing():
            try:
                if pk.is_drill(p):
                    self._drill_retire(p)                      # 演練條目的目標單只來自簽名控制單
                else:
                    self._target_one(p)
                self.pipeline_errors.pop(p, None)
            except Exception as exc:  # noqa: BLE001 - 一條壞不擋別條
                self.pipeline_errors[p] = f"{type(exc).__name__}: {exc}"

    def _target_one(self, p: str):
        es = self.state["entry_state"][p]
        es_key = json.dumps(es, sort_keys=True)
        ledger = self._ledger(p)
        if not ledger.is_file():
            raise ManagerError(f"管道 {p} 的影子帳本不存在")
        with sp.connect_ro(ledger) as db:                      # 先只看狀態：沒變就不讀 K 線
            status_text = db.execute("SELECT status FROM pipeline WHERE id = 1").fetchone()[0]
        if self._last_key.get(p) == (status_text, es_key):
            return
        config, status, times, status_text = ledger_inputs(ledger, with_text=True)
        last = self._last(p)
        if last is not None and last.get("engine") != "native":
            raise ManagerError(f"{p} 的 targets.jsonl 已由 {last.get('engine')} 寫入，不是我方引擎")
        seq = 1 if last is None else last["seq"] + 1
        res = derive_book(config, status, times, es, seq=seq,
                          recorded_at=pd.Timestamp(self.now(), unit="s", tz="UTC"))
        if res is None:
            self._last_key[p] = (status_text, es_key)
            return
        book = res["book"]
        if last is not None and pd.Timestamp(book["as_of_bar"]) < pd.Timestamp(last["as_of_bar"]):
            raise ManagerError(f"{p} 的判定根 {book['as_of_bar']} 早於上一份（{last['as_of_bar']}），拒絕倒退")
        same = (last is not None and last["shadow"] is not None
                and last["shadow"]["n_decisions"] == book["shadow"]["n_decisions"]
                and last["intent_sha256"] == book["intent_sha256"])
        if not same:
            line = encode_book(book)
            try:
                append_line(self._targets_path(p), line)
            except BaseException:
                self._last_book.pop(p, None)                  # 下次重讀檔尾（截掉半行）再接續 seq
                raise
            self._last_book[p] = book
            self._send_pending(p, last_line=line.encode("utf-8"))
        self._last_key[p] = (status_text, es_key)
        if res["done"] and es["role"] == "retiring":
            st = copy.deepcopy(self.state)
            st["retiring"][p] = {**(st["retiring"].get(p) or {}), "done": True, "done_at": iso(self.now())}
            version = st["staged"]["version"] if st["staged"] else st["active_version"]
            self._event(st, "retired_done", version=version, sha=None, pipeline=p,
                        detail={"as_of_bar": book["as_of_bar"], "seq": last["seq"] if same else book["seq"],
                                "entry_state": es})
            self._save(st)

    # ── E4 網關要的：路由條目、風控數值、真倉開啟 ─────────────
    def real_armed(self, login) -> bool:
        """真倉帳號 login 此刻是否已由總台簽名開啟（撤銷後為 False；包管理器壞了一律 False）。"""
        if self.fatal:
            return False
        return bool((self.state.get("real_arm") or {}).get(str(login), {}).get("armed"))

    def _entry_from_store(self, pipeline: str, *, exclude=None) -> dict | None:
        """退役中的條目：在本機保存的包裡找最近一版把它列為條目的那一條（拿 sizing 等路由參數）。"""
        # A higher version can have been rolled back. Pin the last active entry,
        # not a later discarded version or a revival that has not taken effect.
        retired = self.state["retiring"].get(pipeline) or {}
        if "source_version" in retired:
            m = self._manifest(retired["source_version"], retired["source_sha256"])
            item = next((e for e in m["entries"] if e["pipeline"] == pipeline), None)
            if item is None:
                raise ManagerError(f"無法核對管道 {pipeline} 退役前的條目")
            return item
        for v in sorted(self.state["seen_versions"], reverse=True):
            if v == exclude:
                continue
            try:
                m = self._manifest(v, None)
            except (ManagerError, OSError, ValueError, pk.PackageError):
                continue
            e = next((x for x in m["entries"] if x["pipeline"] == pipeline), None)
            if e is not None:
                return e
        return None

    def completed_exits(self) -> dict:
        return {} if self.fatal else copy.deepcopy(self.state.get("completed_exits", {}))

    def routing_entries(self) -> dict:
        """網關的策略登記（pipeline → 條目 + role）：閘門狀態裡的每條（生效中與退役中；退役已完畢、仍未被
        打包端移除的也在，讓網關把倉管到最後）。已生效的待生效包條目優先，未到 effective_at 者沿用目前生效中的包或舊包。"""
        st = self.state
        if self.fatal:
            return {}
        books = []
        if st["staged"]:
            books.append(self._manifest(st["staged"]["version"], st["staged"]["package_sha256"]))
        if st["active_version"]:
            books.append(self._manifest(st["active_version"], st["active_package_sha256"]))
        out = {}
        for p, es in sorted(st["entry_state"].items()):
            candidates = [x for m in books for x in m["entries"] if x["pipeline"] == p]
            transition = ((st["staged"] or {}).get("entries") or {}).get(p)
            e = candidates[0] if candidates else self._entry_from_store(p)
            if transition and not transition["effective"]:
                # A future package must not change mode, sizing, permissions, or caps
                # before this pipeline's bar, including when reviving a route.
                current = next((x for m in books[1:] for x in m["entries"] if x["pipeline"] == p), None)
                if current is None and es["role"] == "retiring":
                    current = self._entry_from_store(p, exclude=st["staged"]["version"])
                e = current
            if e is None:
                continue
            out[p] = {**e, "role": es["role"],
                      "retired_done": bool((st["retiring"].get(p) or {}).get("done"))}
        return out

    def risk_values(self) -> dict | None:
        """生效中的包的風控數值（manifest.risk；與總台 settings.live_gateway.risk 同一份）；還沒有生效的包 ⟹ None。"""
        st = self.state
        if self.fatal or not st["active_version"]:
            return None
        return dict(self._manifest(st["active_version"], st["active_package_sha256"])["risk"])

    # ── 狀態 ──────────────────────────────────────────────
    def summary(self) -> dict:
        st = self.state
        entries = {}
        for p, s in sorted(st["entry_state"].items()):
            last = self._last_book.get(p)
            entries[p] = {**s, "done": bool((st["retiring"].get(p) or {}).get("done")),
                          "last_seq": None if last is None else last["seq"],
                          "last_as_of_bar": None if last is None else last["as_of_bar"],
                          "sent_seq": st["targets_sent"].get(p), "error": self.pipeline_errors.get(p)}
        staged = None
        if st["staged"]:
            s = st["staged"]
            staged = {"version": s["version"], "kind": s["kind"], "staged_at": s["staged_at"],
                      "entries": {p: {"change": e["change"], "effective_at": e["effective_at"],
                                      "effective": e["effective"]} for p, e in sorted(s["entries"].items())}}
        error = self.fatal or self.inbox_error or next(iter(self.step_errors.values()), None)
        return {"enabled": True, "workstation": self.workstation, "active_version": st["active_version"],
                "active_package_sha256": st["active_package_sha256"], "staged": staged, "entries": entries,
                "seen_versions": st["seen_versions"], "queued_events": len(st["queue"]),
                "last_run_at": self.last_run_at, "runs": self.runs, "error": error,
                "errors": {"fatal": self.fatal, "inbox": self.inbox_error, "steps": dict(self.step_errors),
                           "pipelines": dict(self.pipeline_errors)},
                "recent_events": st["recent_events"][-10:],
                "real_arm": {k: {"armed": v.get("armed"), "issued_at": v.get("issued_at")}
                             for k, v in sorted((st.get("real_arm") or {}).items())}}

    def warnings(self) -> list[str]:
        out = []
        if self.fatal:
            out.append(f"包管理器停止：{self.fatal}")
        if self.inbox_error:
            out.append(f"包管理器不收包：{self.inbox_error}")
        out += [f"包管理器 {k} 出錯：{v}" for k, v in sorted(self.step_errors.items())]
        out += [f"策略包管道 {k} 目標單未記：{v}" for k, v in sorted(self.pipeline_errors.items())]
        return out


def from_config(ecfg, outbox, *, project_root: Path | None = None, symbols: dict | None = None,
                now=time.time) -> PackageManager:
    return PackageManager(ecfg.root, outbox, workstation=ecfg.workstation, project_root=project_root,
                          symbols=symbols, now=now)


__all__ = ["PackageManager", "ManagerError", "new_state", "read_pubkey", "read_reserved_magics", "ledger_inputs",
           "target_inputs", "derive_book", "load_last_book", "append_line", "from_config", "EVENT_KIND",
           "TARGET_KIND", "EVENTS"]
