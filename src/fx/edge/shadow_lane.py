"""E2 工作站影子進程：`python -m fx.edge shadow`（設計 §10.2）。由執行器啟動與看管。

- 管道目錄 `<edge root>/shadow/<管道>/`：ledger.sqlite3（與 Mac data/shadow/<管道>/ 同格式，同一個 Journal 類）、
  published.json（發佈器用）、`.ready`（seed 最後才放）、可選 `disabled`。
  只處理「有 .ready 且沒有 disabled」的目錄；每輪重新掃描（新 seed 的自動接上、停用的關掉）。
- 每條管道懶建 Pipeline(host=None)：建構時整段重放並核對帳本 ⟹ 本身就是工作站引擎一致性的驗證；
  失敗記下原因、該管道退避重試（5 秒起倍增、封頂 5 分鐘），不影響其他管道。
- 行情組裝與 Mac 共用 fx.shadow.compose.build_feed；主 K 線庫在 `<edge root>/master`。
- 單實例鎖 `<root>/run/shadow.lock`；SIGTERM/SIGINT（Windows 另有 SIGBREAK）或 `<root>/run/shadow-stop` ⟹ 乾淨退出；
  父進程（執行器）消失 ⟹ 自己退出；Windows 上把自己降到 BELOW_NORMAL 優先級。
- 狀態檔 `<root>/state/shadow_status.json`（原子寫）。

本模組頂層只 import 標準庫與 fx.edge 內的輕模組；pandas、引擎、行情組裝都在用到時才 import
（工作站 import 鏈不許碰 fcntl；工作站上也可能沒有 config/settings.yaml）。
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path

from .filelock import FileLock, LockHeld
from .outbox import atomic_write_json, iso

READY = ".ready"
DISABLED = "disabled"
LEDGER = "ledger.sqlite3"
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")       # 與 fx.shadow.runner.ID_RE 相同
BACKOFF_MIN_S = 5.0
BACKOFF_MAX_S = 300.0
STATUS_SCHEMA = "fx-edge-shadow-status-v1"
EXIT_LOCKED = 3
EXIT_CONFIG = 6


def ready_pipelines(root: Path) -> list[str]:
    """有 .ready、沒有 disabled、帳本存在的管道代號（排序）。"""
    try:
        entries = sorted(Path(root).iterdir())
    except OSError:
        return []
    return [p.name for p in entries
            if ID_RE.fullmatch(p.name) and not p.is_symlink() and p.is_dir()
            and (p / READY).is_file() and not (p / DISABLED).exists() and (p / LEDGER).is_file()]


def _backoff(fails: int) -> float:
    return min(BACKOFF_MAX_S, BACKOFF_MIN_S * (2 ** max(0, fails - 1)))


def _iso_or_none(value):
    if value is None:
        return None
    try:
        return value.isoformat()
    except AttributeError:
        return str(value)


class ShadowLane:
    """一個進程裡的多條影子管道。step() 跑一輪；run() 迴圈到 stop。"""

    def __init__(self, root: Path, feed, *, status_file: Path | None = None, clock=None, wall=time.time,
                 mono=time.monotonic, pipeline_factory=None, journal_factory=None, log=None):
        self.root = Path(root)
        self.feed = feed
        self.status_file = Path(status_file) if status_file is not None else None
        self.clock = clock                 # None ⟹ Pipeline.tick() 用自己的現在時刻；測試給固定時鐘
        self.wall, self.mono = wall, mono
        if pipeline_factory is None:
            from ..shadow.runner import Pipeline as pipeline_factory
        if journal_factory is None:
            from ..shadow.journal import Journal as journal_factory
        self.pipeline_factory = pipeline_factory
        self.journal_factory = journal_factory
        self.log = log or (lambda msg: print(msg, file=sys.stderr, flush=True))
        self.workers: dict = {}
        self.info: dict[str, dict] = {}
        self.started_at = wall()
        self.rounds = 0

    # ── 管道狀態 ─────────────────────────────────────────
    def _entry(self, name: str) -> dict:
        return self.info.setdefault(name, {"state": "new", "error": None, "fails": 0, "retry_in_s": None,
                                           "_retry_at": 0.0, "last_tick_at": None, "last_ok_at": None,
                                           "as_of": None, "last_bar_time": None, "trades": None,
                                           "ledger_state": None, "ticks": 0})

    def _close(self, name: str):
        w = self.workers.pop(name, None)
        if w is not None:
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass

    def _fail(self, name: str, journal, exc: BaseException, where: str):
        """記下錯誤、退避；照 Mac _run 把錯誤寫進帳本狀態（同一條訊息不重寫）。"""
        e = self._entry(name)
        self._close(name)
        message = f"{type(exc).__name__}: {exc}"
        e["fails"] += 1
        delay = _backoff(e["fails"])
        e.update(state="error", error=f"{where}：{message}", _retry_at=self.mono() + delay, retry_in_s=delay)
        if e.get("_logged") != message:
            self.log(f"{name}：{where}失敗（{delay:.0f} 秒後重試）：{message}")
            e["_logged"] = message
        if journal is None:
            return
        try:
            from ..shadow.execution import IncrementalAuditError
            _, status = journal.info()
            if str(status.get("error", "")).startswith(IncrementalAuditError.PREFIX):
                return
            if status.get("error") != message:
                journal.set_status({**status, "state": "error", "error": message})
        except Exception as storage_error:  # noqa: BLE001
            self.log(f"{name}：錯誤狀態寫不進帳本（{type(storage_error).__name__}: {storage_error}）")

    def _observe(self, name: str, worker):
        e = self._entry(name)
        status = getattr(worker, "status", None) or {}
        market = getattr(worker, "market", None)
        last_bar = None
        try:
            if market is not None and not market.empty:
                last_bar = _iso_or_none(market["time"].iloc[-1])
        except Exception:  # noqa: BLE001
            last_bar = None
        ledgers = getattr(worker, "ledgers", None) or {}
        e.update(as_of=_iso_or_none(status.get("as_of")), last_bar_time=last_bar,
                 ledger_state=status.get("state"), ledger_error=status.get("error"),
                 trades=len(ledgers.get("trades") or []),
                 network_outage_misses=status.get("network_outage_misses"))

    # ── 一輪 ────────────────────────────────────────────
    def step(self):
        self.rounds += 1
        names = ready_pipelines(self.root)
        for gone in [n for n in self.workers if n not in names]:
            self._close(gone)
        for gone in [n for n in self.info if n not in names]:
            d = self.root / gone
            if (d / DISABLED).exists():
                self.info[gone].update(state="disabled", retry_in_s=None)
            else:
                self.info.pop(gone)
        # Disabled lanes may first be discovered after a restart. Acknowledge only
        # after releasing their worker, and never acknowledge a name about to tick.
        from .shadow_retirement import acknowledge_stopped
        for path in self.root.glob("*/disabled"):
            d = path.parent
            if d.name not in names and ID_RE.fullmatch(d.name) and not d.is_symlink() and (d / READY).is_file():
                try:
                    acknowledge_stopped(d)
                except (OSError, ValueError) as exc:
                    self.log(f"{d.name}：無法保存停推確認（{type(exc).__name__}）")
        routes = getattr(self.feed, "routes", None) or {}
        for name in names:
            e = self._entry(name)
            if name not in self.workers and self.mono() < e["_retry_at"]:
                e["retry_in_s"] = round(e["_retry_at"] - self.mono(), 1)
                continue
            journal = None
            from .shadow_resources import working_set_mib
            wall_start, cpu_start = time.perf_counter(), time.process_time()
            building = name not in self.workers
            rss_before = working_set_mib() if building else None
            try:
                journal = self.journal_factory(self.root / name)
                if name not in self.workers:
                    cfg, status = journal.info()
                    from ..shadow.execution import IncrementalAuditError
                    if str(status.get("error", "")).startswith(IncrementalAuditError.PREFIX):
                        e.update(state="audit_failed", error="增量等價稽核失敗，已停止此管道", retry_in_s=None)
                        continue
                    route = routes.get(cfg.get("symbol"))
                    if route and route.get("mode") == "paused":
                        e.update(state="paused", error="來源路由暫停", retry_in_s=None)
                        continue
                    t0 = self.mono()
                    try:
                        self.workers[name] = self.pipeline_factory(journal, self.feed.live,
                                                                   **self.feed.pipeline_kwargs(),
                                                                   host=None, targets=None, executor_label="edge")
                    except Exception as exc:  # noqa: BLE001 - 重放核對失敗等：該管道退避
                        self._fail(name, journal, exc, "建立（重放核對）")
                        continue
                    e["built_in_s"] = round(self.mono() - t0, 2)
                worker = self.workers[name]
                e["last_tick_at"] = iso(self.wall())
                if self.clock is not None:
                    worker.tick(now=self.clock())
                else:
                    worker.tick()
                e["ticks"] += 1
                e.update(state="running", error=None, fails=0, _retry_at=0.0, retry_in_s=None,
                         last_ok_at=iso(self.wall()))
                e.pop("_logged", None)
                self._observe(name, worker)
                cfg = getattr(worker, "config", None)
                if isinstance(cfg, dict):
                    elapsed = time.perf_counter() - wall_start
                    cpu = (time.process_time() - cpu_start) * 100 / max(elapsed, 1e-9) / (os.cpu_count() or 1)
                    costs = e.setdefault("placement_cost", {})
                    costs.update({k: cfg.get(k) for k in ("symbol", "timeframe", "warmup_days",
                                                          "version", "sheet_sha256", "code_sha256", "deps_sha256")})
                    costs["cpu_pct"] = max(costs.get("cpu_pct", 0), round(min(100.0, max(0.0, cpu)), 3))
                    if rss_before is not None:
                        rss = working_set_mib()
                        if rss is not None:
                            costs["memory_mib"] = max(0, rss - rss_before)
                    costs["external_sha256"] = (getattr(worker, "status", {}) or {}).get(
                        "cot_composite_manifest_sha256")
            except Exception as exc:  # noqa: BLE001 - 一條管道出錯不影響其他管道
                self._fail(name, journal, exc, "推進")
        self.write_status()

    def status(self) -> dict:
        return {"schema": STATUS_SCHEMA, "pid": os.getpid(), "started_at": iso(self.started_at),
                "now": iso(self.wall()), "rounds": self.rounds, "root": str(self.root),
                "pipelines": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
                              for k, v in sorted(self.info.items())}}

    def write_status(self):
        if self.status_file is None:
            return
        try:
            atomic_write_json(self.status_file, self.status())
        except OSError as e:
            self.log(f"寫影子狀態檔失敗：{e}")

    def close(self):
        for name in list(self.workers):
            self._close(name)

    def run(self, stop: threading.Event, poll_seconds: float, *, should_stop=None):
        try:
            while not stop.is_set():
                if should_stop is not None and should_stop():
                    break
                self.step()
                if should_stop is not None and should_stop():
                    break
                stop.wait(poll_seconds)
        finally:
            self.close()
            self.write_status()


# ── 進程層：父進程看守、優先級、訊號 ─────────────────────────
class ParentWatch:
    """父進程（執行器）還在不在。Windows 開一個 SYNCHRONIZE handle（不怕 PID 重用）；POSIX 看 getppid 與 kill 0。"""

    def __init__(self, pid: int | None):
        self.pid = pid
        self._handle = None
        if pid is None:
            return
        if os.name == "nt":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = ctypes.c_void_p
            SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION = 0x00100000, 0x1000
            h = k32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            self._k32 = k32
            self._handle = h or None
            self._gone_at_start = not h
        else:
            self._was_parent = os.getppid() == pid

    def alive(self) -> bool:
        if self.pid is None:
            return True
        if os.name == "nt":
            if self._handle is None:
                return not self._gone_at_start
            import ctypes
            self._k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            WAIT_OBJECT_0 = 0
            return self._k32.WaitForSingleObject(ctypes.c_void_p(self._handle), 0) != WAIT_OBJECT_0
        if self._was_parent:
            return os.getppid() == self.pid
        try:
            os.kill(self.pid, 0)          # POSIX：0 號訊號只探測，不送任何東西（Windows 上不能這樣用）
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True


def lower_priority():
    """Windows：BELOW_NORMAL_PRIORITY_CLASS。其他平台不動。回傳是否設成功。"""
    if os.name != "nt":
        return False
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        return bool(k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00004000))
    except Exception:  # noqa: BLE001
        return False


def _install_signals(stop: threading.Event) -> dict:
    import signal
    if threading.current_thread() is not threading.main_thread():
        return {}
    old = {}
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                old[sig] = signal.signal(sig, lambda *_: stop.set())
            except (OSError, ValueError):
                pass
    return old


def _restore_signals(old: dict):
    import signal
    for sig, h in old.items():
        try:
            signal.signal(sig, h)
        except (OSError, ValueError):
            pass


def ensure_data_dir_env(project_root: Path, edge_root: Path):
    """工作站上沒有 config/settings.yaml 時，fx.shadow.feed 在 import 時讀 data_dir 會失敗；
    指一個工作站本機的位置（只用來算點差樣本庫路徑，工作站不跑那道閘門）。"""
    if os.environ.get("FX_DATA_DIR"):
        return
    if not (Path(project_root) / "config" / "settings.yaml").is_file():
        os.environ["FX_DATA_DIR"] = str(Path(edge_root) / "data")


def main(ecfg, st: dict, *, project_root: Path | None = None, parent_pid: int | None = None,
         poll_seconds: float | None = None, once: bool = False, stop: threading.Event | None = None,
         clock=None) -> int:
    """回傳碼：0 正常停止，3 已有實例，6 設定／行情組裝錯誤。"""
    from ..data import config
    project_root = Path(project_root) if project_root is not None else config.ROOT
    stop = stop or threading.Event()
    lower_priority()
    watch = ParentWatch(parent_pid)
    lock = FileLock(ecfg.shadow_lock_file)
    try:
        lock.acquire(note=str(os.getpid()))
    except LockHeld:
        sys.stderr.write(f"影子進程已在跑（{ecfg.shadow_lock_file}）\n")
        return EXIT_LOCKED
    old_sigs: dict = {}
    lane = None
    try:
        try:
            ecfg.shadow_stop_file.unlink()          # 上次留下的停止請求不該擋住這一次
        except OSError:
            pass
        ensure_data_dir_env(project_root, ecfg.root)
        try:
            from ..shadow.compose import build_feed
            feed = build_feed(st, ecfg.live_dir, ecfg.bridge_state, master_root=ecfg.master_dir)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"影子進程沒有啟動：行情組裝失敗：{type(e).__name__}: {e}\n")
            try:
                atomic_write_json(ecfg.shadow_status_file, {"schema": STATUS_SCHEMA, "pid": os.getpid(),
                                                            "now": iso(time.time()), "pipelines": {},
                                                            "error": f"行情組裝失敗：{type(e).__name__}: {e}"})
            except OSError:
                pass
            return EXIT_CONFIG
        ecfg.shadow_dir.mkdir(parents=True, exist_ok=True)
        lane = ShadowLane(ecfg.shadow_dir, feed, status_file=ecfg.shadow_status_file, clock=clock)
        old_sigs = _install_signals(stop)
        poll = float(poll_seconds if poll_seconds is not None else ecfg.shadow_poll_seconds)
        print(f"工作站影子進程已啟動：管道目錄 {ecfg.shadow_dir}；每 {poll:g} 秒一輪", flush=True)

        def should_stop():
            if not watch.alive():
                sys.stderr.write("執行器已不在，影子進程退出\n")
                return True
            if ecfg.shadow_stop_file.exists():
                try:
                    ecfg.shadow_stop_file.unlink()
                except OSError:
                    pass
                return True
            return False

        if once:
            lane.step()
            lane.close()
            return 0
        lane.run(stop, poll, should_stop=should_stop)
        return 0
    finally:
        _restore_signals(old_sigs)
        lock.release()
        if lane is not None:
            print("工作站影子進程已停止。", flush=True)


# ── 執行器側：看管影子子進程 ─────────────────────────────
RESTART_MIN_S = 5.0
RESTART_MAX_S = 60.0
HEALTHY_RUN_S = 60.0           # 跑超過這麼久才算「穩定過」，退避從頭算
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def child_argv(root: Path, parent_pid: int, poll_seconds: float | None = None) -> list[str]:
    """根目錄與輪詢間隔都由執行器傳下去（子進程自己讀的設定可能與執行器手上的不同）。"""
    return [sys.executable, *(["-B"] if sys.flags.dont_write_bytecode else []), "-m", "fx.edge", "shadow",
            "--root", str(root), "--parent-pid", str(int(parent_pid)),
            *(["--poll-seconds", repr(float(poll_seconds))] if poll_seconds is not None else [])]


class Supervisor:
    """執行器裡看管 `python -m fx.edge shadow`：死了退避重啟（5 秒起倍增、封頂 60 秒）；stop() 先請求、再 terminate、再 kill。"""

    def __init__(self, argv: list[str], *, stop_file: Path, cwd=None, popen=None, mono=time.monotonic,
                 wall=time.time):
        import subprocess
        self.argv = list(argv)
        self.stop_file = Path(stop_file)
        self.cwd = cwd
        self.popen = popen or subprocess.Popen
        self.mono, self.wall = mono, wall
        self.proc = None
        self.starts = 0
        self.fails = 0
        self.next_start = 0.0
        self.started_mono = None
        self.started_at = None
        self.last_exit = None
        self.last_exit_at = None
        self.error = None

    def _start(self):
        import subprocess
        kw = {"stdin": subprocess.DEVNULL, "cwd": self.cwd}
        if os.name == "nt":                 # 執行器沒有主控台時別讓子進程彈出視窗；一出生就是較低優先級
            kw["creationflags"] = CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS
        try:
            self.stop_file.unlink()
        except OSError:
            pass
        self.proc = self.popen(self.argv, **kw)
        self.starts += 1
        self.started_mono = self.mono()
        self.started_at = iso(self.wall())
        self.error = None

    def _schedule_restart(self):
        self.fails += 1
        delay = min(RESTART_MAX_S, RESTART_MIN_S * (2 ** (self.fails - 1)))
        self.next_start = self.mono() + delay

    def poll(self):
        if self.proc is not None:
            rc = self.proc.poll()
            if rc is None:
                return
            ran = self.mono() - (self.started_mono or self.mono())
            self.proc = None
            self.last_exit, self.last_exit_at = rc, iso(self.wall())
            if ran >= HEALTHY_RUN_S:
                self.fails = 0
            self._schedule_restart()
            sys.stderr.write(f"影子進程退出（碼 {rc}），{self.next_start - self.mono():.0f} 秒後重啟\n")
            return
        if self.mono() < self.next_start:
            return
        try:
            self._start()
        except OSError as e:
            self.error = f"啟動影子進程失敗：{e}"
            self._schedule_restart()

    def stop(self, timeout: float = 10.0):
        import subprocess
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            self.stop_file.parent.mkdir(parents=True, exist_ok=True)
            self.stop_file.write_text("stop\n", encoding="utf-8")
        except OSError:
            pass
        if os.name == "nt":
            # Windows 的 terminate 就是硬殺：先給停止檔一點時間（輪與輪之間才看得到）
            try:
                p.wait(min(timeout, 5.0))
            except subprocess.TimeoutExpired:
                pass
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    pass
        self.last_exit, self.last_exit_at = p.poll(), iso(self.wall())

    def summary(self) -> dict:
        running = self.proc is not None and self.proc.poll() is None
        return {"running": running, "pid": self.proc.pid if running else None, "starts": self.starts,
                "restarts": max(0, self.starts - 1), "started_at": self.started_at,
                "last_exit": self.last_exit, "last_exit_at": self.last_exit_at,
                "next_start_in_s": (round(max(0.0, self.next_start - self.mono()), 1)
                                    if self.proc is None else None),
                "error": self.error}
