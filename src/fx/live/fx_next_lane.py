"""fx-next 實盤 lane（實盤並軌 P2：只記不送，不碰任何帳戶）。

每條登記的 fx-next 規則（config/fx_next_live.yaml）在每根判定 K 線收盤後，用 MT4 實時 M1 由上線交易日重跑上游
原引擎到 T，把「此刻應有的持倉」記成一份目標持倉單（fx.target_book，engine "fx_next"），寫到與 P1 相同的
``<live_targets>/<管道>/targets.jsonl``。結果不進篩選、不進影子賬本、不上控制台。

數據（與影子 lane 同源同口徑）：
- 上線之後：``ContinuousLiveStore``（同一份 shadow_feed_merge.yaml 路由，含 failover 寬限）讀 MT4 實時 M1，
  只收已收盤分鐘（讀到 now.floor('min') 為止），用影子 runner 的 ``_admit`` 判缺口（券商確認無報價的
  分鐘才可越過；報價無效的分鐘當缺口），接收後只追加、永不改寫（``<lane>/<管道>/bars/<日>.parquet``）。
- 上線之前的暖機：倉庫歷史 M1（data/m1，只讀）切 [上線交易日 − warmup_days, 上線時刻)，第一次就緒時凍結成
  ``warmup.parquet`` 並記 sha256（之後不再讀倉庫歷史，歷史檔被改寫也不影響已上線的管道）。

判定時刻（與上游引擎同口徑，見 fx_next_registry.TIMEFRAME_MINUTES）：判定根在 B 收盤；引擎在「B 之後第一根
有報價的分鐘」m_B 開市才落實 B 收盤時的決定（入場、平倉），所以每根判定根用 t ≤ m_B 的數據重跑一次，
as_of_bar = B，valid_until = m_B 所在那根判定 K 線的收盤（下一份目標應到的時刻）。每根判定根都記一份（停機後
補跑亦然），所以目標序列只取決於數據，不取決於輪詢時機或崩潰點。

崩潰安全（kill -9 任何時刻）：
- 進度的唯一真相是 targets.jsonl 最後一份的 as_of_bar：重啟後從它之後的判定根接著算；
- 每根判定根的寫入次序：新平倉交易（trades.jsonl，按上游意圖編號去重）→ 目標持倉單（seq 緊接上一份）；
  記完交易、未記目標就崩潰 ⟹ 重算同一根，交易已在就不重記，目標照記；檔尾半行由讀取端截掉；
- 已接收的分鐘先落盤再計算；暖機快照先寫數據、後寫 init.json；
- 每次重跑都核對已記交易：重算結果與已記不同 ⟹ 該份目標 invalid（fail closed），不改已記交易。
"""
from __future__ import annotations

import fcntl
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from ..data import config
from ..external import fx_next_backend as fnb
from .fx_next_map import build_book
from .fx_next_registry import TIMEFRAME_MINUTES, load_registry, pin_problems, upstream_pins
from .recorder import TargetRecorder, targets_root

WORKER = fnb.WORKER.with_name("fx_next_live_worker.py")
PRICE_FIELDS = fnb.PRICE_FIELDS
QUOTE_COLS = [f"{s}_{f}" for s in ("bid", "ask") for f in ("open", "high", "low", "close")]
OUTAGE = "network_outage"
# network_outage：這一分鐘是本機斷網後補回的根（主K線設計 §15）。舊的已接收分鐘檔沒有這一欄 ⟹ 視為沒有斷網。
BAR_COLS = ["time", *PRICE_FIELDS, "source", "backfill", OUTAGE]
MISSES_FILE = "outage_misses.jsonl"
NY = "America/New_York"
M1 = pd.Timedelta(minutes=1)
RETRY_AFTER_S = 30.0
PIN_RETRY_S = 300.0                       # 引擎碼／套件釘子不符：等人處理，5 分鐘才再起一次工作端核對


# ── 路徑與設定 ─────────────────────────────────────────
def lane_settings(settings: dict | None = None) -> dict:
    settings = config.settings() if settings is None else settings
    raw = dict(settings.get("fx_next_live") or {})
    return {"directory": raw.get("directory", "data/live_fxnext"),
            "poll_seconds": float(raw.get("poll_seconds", 10)),
            "request_timeout_s": float(raw.get("request_timeout_s", 600))}


def lane_root(settings: dict | None = None) -> Path:
    """FX_FXNEXT_LIVE_DIR > settings.fx_next_live.directory（預設 data/live_fxnext）。"""
    env = os.environ.get("FX_FXNEXT_LIVE_DIR")
    if env:
        return Path(env)
    path = Path(lane_settings(settings)["directory"])
    return path if path.is_absolute() else config.ROOT / path


# ── 故障注入（只供 kill -9 測試；未設環境變數時不做任何事）──────────
_CRASH_COUNTS: dict[str, int] = {}


def _crash_due(name: str) -> bool:
    spec = os.environ.get("FX_FXNEXT_CRASH_AT")
    if not spec:
        return False
    point, _, nth = spec.partition(":")
    if point != name:
        return False
    _CRASH_COUNTS[name] = _CRASH_COUNTS.get(name, 0) + 1
    return _CRASH_COUNTS[name] == int(nth or 1)


def _crash_point(name: str):
    if _crash_due(name):
        os.kill(os.getpid(), signal.SIGKILL)


# ── 判定根（與上游 build_timeframe_bars 同口徑）─────────────
def _to_ts(minutes) -> pd.DatetimeIndex:
    return pd.to_datetime(np.asarray(minutes, dtype="int64") * 60, unit="s", utc=True)


def bucket_keys(minutes: np.ndarray, tf: str) -> np.ndarray:
    minutes = np.asarray(minutes, dtype="int64")
    if tf != "D1":
        return minutes // TIMEFRAME_MINUTES[tf]
    local = _to_ts(minutes).tz_convert(NY)
    day = local.tz_localize(None).normalize() + pd.to_timedelta((local.hour >= 17).astype(int), unit="D")
    return (day.as_unit("ns").asi8 // (86400 * 10**9)).astype("int64")


def bucket_end(minute: int, tf: str) -> int:
    """minute 所在判定 K 線的名義收盤（紀元分鐘）。"""
    if tf != "D1":
        size = TIMEFRAME_MINUTES[tf]
        return (int(minute) // size + 1) * size
    day = int(bucket_keys(np.array([minute]), "D1")[0])
    close = (pd.Timestamp(day * 86400, unit="s") + pd.Timedelta(hours=17)).tz_localize(NY).tz_convert("UTC")
    return int(close.timestamp() // 60)


def decision_events(minutes: np.ndarray, tf: str, go_live_min: int, after_min: int | None):
    """[(B, m_B, valid_until)]：判定根 B 收盤後第一根分鐘 m_B（≥ 上線時刻），只取 B > after_min。"""
    minutes = np.asarray(minutes, dtype="int64")
    if minutes.size < 2:
        return []
    keys = bucket_keys(minutes, tf)
    idx = np.flatnonzero((keys[1:] != keys[:-1]) & (minutes[1:] >= go_live_min)) + 1
    out = []
    for j in idx:
        b = bucket_end(int(minutes[j - 1]), tf)
        if after_min is not None and b <= after_min:
            continue
        out.append((b, int(minutes[j]), bucket_end(int(minutes[j]), tf)))
    return out


def _minute(ts) -> int:
    return int(pd.Timestamp(ts).timestamp() // 60)


# ── 檔案小工具 ─────────────────────────────────────────
def _fsync_dir(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_bytes(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _atomic_json(path: Path, payload: dict):
    _atomic_bytes(path, (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode("utf-8"))


def _atomic_parquet(frame: pd.DataFrame, path: Path):
    from ..bridge.livestore import atomic_write_parquet
    atomic_write_parquet(frame, path)


def _norm_bars(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.reindex(columns=BAR_COLS).copy()
    out["time"] = pd.to_datetime(out["time"], utc=True).dt.as_unit("ns")
    for c in PRICE_FIELDS:
        out[c] = pd.to_numeric(out[c], errors="coerce").astype("float64")
    out["volume"] = out["volume"].fillna(0.0)
    out["source"] = out["source"].astype(str)
    out["backfill"] = out["backfill"].fillna(False).astype(bool)
    from ..shadow.execution import outage_mask
    out[OUTAGE] = outage_mask(out[OUTAGE])
    return out.reset_index(drop=True)


def _sha_file(path: Path) -> str:
    from .fx_next_registry import sha256_file
    return sha256_file(path)


# ── 行情（與影子 runner 同源同口徑）──────────────────────────
class MarketFeed:
    def __init__(self, live, *, symbols: dict, history_dir: Path, closures=None, broker_empty=None, delay_s=180.0):
        self.live, self.symbols, self.history_dir = live, symbols, Path(history_dir)
        self.closures, self.broker_empty = closures or {}, broker_empty
        self.delay = pd.Timedelta(seconds=float(delay_s))

    @classmethod
    def from_settings(cls, settings: dict):
        from ..bridge.collection import merged_symbols
        from ..bridge.httpd import paths_from_settings
        from ..bridge.livestore import LiveStore
        from ..shadow.feed import ContinuousLiveStore, load_routes
        from ..shadow.runner import BrokerEmpty, load_closures

        live_dir, state_file = paths_from_settings(settings, config.ROOT)
        symbols = config.symbols()
        delay = float(settings.get("bridge", {}).get("live_max_delay_s", 180))
        from ..master.adapters import wrap as wrap_master

        raw_live = LiveStore(live_dir)
        live, broker_empty = wrap_master(ContinuousLiveStore(raw_live, symbols, load_routes()),
                                         BrokerEmpty(state_file), raw_live, symbols, settings=settings)
        if hasattr(live, "policy") and (set(live.policy.get("symbols") or ()) - set(symbols)):
            symbols = merged_symbols(symbols)
            if hasattr(live, "inner") and hasattr(live.inner, "symbols"):
                live.inner.symbols = symbols
        return cls(live, symbols=symbols,
                   history_dir=config.data_dir(), closures=load_closures((settings.get("shadow") or {}).get("closures", [])),
                   broker_empty=broker_empty, delay_s=delay)

    def history(self, symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        from ..data import store
        years = range(start.year, (end - M1).year + 1)
        df = store.read_m1(self.history_dir, symbol, years=years)
        if df.empty:
            return _norm_bars(pd.DataFrame(columns=BAR_COLS))
        t = pd.to_datetime(df["time"], utc=True)
        part = df.loc[(t >= start) & (t < end)].copy()
        part["source"] = "history:" + part.get("source", pd.Series("repo", index=part.index)).astype(str)
        part["backfill"] = False
        part = _norm_bars(part).sort_values("time", kind="stable")
        if part["time"].duplicated().any():
            raise ValueError(f"{symbol} 倉庫歷史 M1 有重複時間")
        return part.reset_index(drop=True)

    def last_expected_before(self, source: str, symbol: str, end: pd.Timestamp):
        from ..shadow.runner import _expected
        session = self.symbols[symbol]["session"]
        minutes = pd.date_range(end - pd.Timedelta(days=7), end, freq="min", inclusive="left")
        mask = _expected(minutes, session, self.closures.get((source, symbol), ()))
        return minutes[mask][-1] if mask.any() else None

    def admit(self, source: str, symbol: str, cursor: pd.Timestamp, now: pd.Timestamp):
        """(已收盤且可接收的新分鐘, 缺口起點或 None, 狀態)。照 shadow.runner.Pipeline.tick 的讀取與接收口徑。"""
        from ..shadow.runner import _admit, _expected, _first_expected, failover_confirmed

        session = self.symbols[symbol]["session"]
        closures = self.closures.get((source, symbol), ())
        route = self.live.route_for(symbol) if hasattr(self.live, "route_for") else None
        failover = bool(route and route.get("enabled") and route.get("mode") == "failover"
                        and route.get("primary") == source)
        closed_before = now.floor("min")
        empty = _norm_bars(pd.DataFrame(columns=BAR_COLS))
        if cursor >= closed_before:
            return empty, None, "current"
        kwargs = {"start": cursor, "end": closed_before}
        if failover:
            kwargs["now"] = now
        market = self.live.read(source, symbol, **kwargs)
        waiting_since = market.attrs.pop("failover_waiting_since", None)
        if waiting_since is not None:
            waiting_since = pd.to_datetime(waiting_since, utc=True)
        if "source" not in market:
            market = market.assign(source=source)
        market = market.rename(columns={"ticks": "volume"})
        if "backfill" not in market:
            market["backfill"] = False
        if "master_flags" in market:              # 只認本機主 K 線的旗標（與影子同一口徑）
            from ..shadow.execution import outage_from_flags
            market[OUTAGE] = pd.Series(outage_from_flags(market["master_flags"]), index=market.index, dtype=object)
        numeric = market.loc[:, QUOTE_COLS].apply(pd.to_numeric, errors="coerce")
        invalid = ~np.isfinite(numeric.to_numpy(dtype=float, na_value=np.nan)).all(axis=1)
        blocked = market.loc[invalid, "time"]
        market = market.loc[~invalid].reset_index(drop=True)
        confirmed, preserve = None, False
        be = self.broker_empty
        if be is not None:
            if failover:
                # 與影子 runner 同一口徑：兩來源都確認才略過；備援停更超過門檻後改憑主來源。
                confirmed, _proof = failover_confirmed(be, route, symbol, now)
            elif (route and route.get("enabled") and route.get("mode") == "merged" and route.get("primary") == source
                    and hasattr(be, "ranges_for_route")):
                preserve = True
                confirmed = lambda: be.ranges_for_route(route["primary"], route["fallback"]["source"], symbol,
                                                        route["fallback"]["start_utc_inclusive"])
            else:
                sources = (self.live.sources_for(source, symbol) if hasattr(self.live, "sources_for") else (source,))
                if len(sources) > 1 and hasattr(be, "ranges_for_sources"):
                    confirmed = lambda: be.ranges_for_sources(sources, symbol)
                else:
                    confirmed = lambda: be.ranges(source, symbol)
        if waiting_since is not None:
            blocked = blocked.loc[blocked < waiting_since]
        eligible, gap, _skipped = _admit(market.loc[market["time"] >= cursor], cursor, session, closures, confirmed,
                                         blocked=blocked, preserve_range_boundaries=preserve)
        if gap is not None:
            state = "gap"
        else:
            next_bar = cursor if eligible.empty else eligible["time"].iloc[-1] + M1
            stale_end = (now - self.delay).floor("min")
            if waiting_since is not None:
                stale_end = min(stale_end, waiting_since)
            if _first_expected(next_bar, stale_end, session, closures) is not None:
                state = "stale"
            elif not _expected(pd.DatetimeIndex([closed_before]), session, closures)[0]:
                state = "closed"
            else:
                state = "current"
        return _norm_bars(eligible) if not eligible.empty else empty, gap, state


# ── 長駐工作端 ─────────────────────────────────────────
class PinMismatch(RuntimeError):
    """工作端回報的引擎碼雜湊或已裝套件與登記的釘子不符：那條管道暫停（同其他釘子不符）。"""


def worker_pin_problems(spec, info: dict) -> list[str]:
    """工作端 hello 的版本資訊對登記：引擎碼 sha256（登記了才比）、venv 已裝套件對 requirements.lock（工作端有回報才比）。"""
    out = []
    want = getattr(spec, "engine_code_sha256", None)
    if want is not None:
        got = info.get("engine_code_sha256")
        if got != want:
            out.append(f"上游引擎碼 sha256 不符：登記 {want[:12]}，工作端回報 {str(got)[:12]}")
    lock = info.get("lock_check")
    if isinstance(lock, dict) and not lock.get("ok"):
        out.append("工作端 venv 已裝套件與 requirements.lock 不符：" + "、".join(map(str, (lock.get("problems") or [])[:5])))
    return out


class WorkerFailed(RuntimeError):
    """工作端進程死亡、逾時或協議錯亂：要重啟。"""


class WorkerRequestError(RuntimeError):
    """工作端回報請求失敗（進程仍健在）。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class WorkerClient:
    def __init__(self, cfg: dict, *, workdir: Path, log_path: Path, timeout_s: float):
        self.cfg, self.workdir, self.log_path, self.timeout_s = cfg, Path(workdir), Path(log_path), timeout_s
        self.proc = None
        self._buf = b""
        self.info = None

    def start(self):
        state = fnb.availability({"fx_next_backend": {"upstream_root": str(self.cfg["upstream_root"]),
                                                       "venv_python": str(self.cfg["venv_python"])}})
        if not state["ready"]:
            raise fnb.BackendUnavailable("；".join(state["problems"]))
        data_root = self.workdir / "fx-next-data"
        data_root.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FX_", "PYTHON", "VIRTUAL_ENV"))}
        env.update(PYTHONPATH=str(Path(self.cfg["upstream_root"]) / "src"), PYTHONDONTWRITEBYTECODE="1",
                   PYTHONNOUSERSITE="1", PYTHONUNBUFFERED="1", FX_NEXT_DATA_ROOT=str(data_root))
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "ab")
        try:
            self.proc = subprocess.Popen([str(self.cfg["venv_python"]), "-B", str(WORKER)], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=log, cwd=str(self.workdir), env=env)
        finally:
            log.close()
        self._buf = b""
        self.info = self.call({"op": "hello"}, timeout=120)
        return self.info

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def call(self, request: dict, timeout: float | None = None) -> dict:
        if not self.alive:
            raise WorkerFailed("工作端未運行")
        try:
            self.proc.stdin.write((json.dumps(request, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self.kill()
            raise WorkerFailed(f"寫入工作端失敗：{exc}") from None
        deadline = time.monotonic() + (self.timeout_s if timeout is None else timeout)
        fd = self.proc.stdout.fileno()
        with selectors.DefaultSelector() as sel:
            sel.register(fd, selectors.EVENT_READ)
            while b"\n" not in self._buf:
                left = deadline - time.monotonic()
                if left <= 0:
                    self.kill()
                    raise WorkerFailed(f"工作端逾時（{request.get('op')}）")
                if not sel.select(left):
                    continue
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    rc = self.proc.poll()
                    self.kill()
                    raise WorkerFailed(f"工作端已退出（退出碼 {rc}），詳見 {self.log_path}")
                self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        try:
            reply = json.loads(line.decode("utf-8"))
        except ValueError:
            self.kill()
            raise WorkerFailed("工作端回覆不是 JSON") from None
        if not reply.get("ok"):
            raise WorkerRequestError(reply.get("code"), reply.get("error") or "工作端請求失敗")
        return reply

    def kill(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            for stream in (self.proc.stdin, self.proc.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
        self.proc = None

    def close(self):
        if self.alive:
            try:
                self.call({"op": "shutdown"}, timeout=5)
            except (WorkerFailed, WorkerRequestError):
                pass
        self.kill()


def _arrays(frame: pd.DataFrame):
    t = (pd.to_datetime(frame["time"], utc=True).dt.as_unit("ns").to_numpy("datetime64[ns]").view("int64")
         // 60_000_000_000).astype("int64")
    return t, {name: frame[name].to_numpy("float64") for name in PRICE_FIELDS}


class WorkerEvaluator:
    """一條管道一個工作端進程（崩潰只影響那一條）。"""

    def __init__(self, spec, cfg: dict, *, workdir: Path, timeout_s: float):
        self.spec = spec
        self.client = WorkerClient(cfg, workdir=workdir, log_path=workdir / f"{spec.id}.err.log", timeout_s=timeout_s)
        self.rows = None

    @property
    def info(self) -> dict:
        return self.client.info or {}

    def init(self, frame: pd.DataFrame):
        if not self.client.alive:
            self.client.start()
        t, prices = _arrays(frame)
        npz = self.client.workdir / f"{self.spec.id}.init.npz"
        np.savez(npz, t_minutes=t, **prices)
        try:
            reply = self.client.call({"op": "init", "pipeline": self.spec.id, "rule_path": str(self.spec.rule),
                                      "version": self.spec.version, "symbol": self.spec.symbol, "npz_path": str(npz)})
        finally:
            npz.unlink(missing_ok=True)
        if reply["rule_sha256"] != self.spec.rule_sha256:
            raise WorkerRequestError("RULE_SHA", "工作端算出的規則檔 sha256 與登記不符")
        self.rows = reply["rows"]
        return reply

    def append(self, frame: pd.DataFrame):
        t, prices = _arrays(frame)
        reply = self.client.call({"op": "append", "pipeline": self.spec.id, "t": t.tolist(),
                                  "prices": {k: v.tolist() for k, v in prices.items()}})
        self.rows = reply["rows"]

    def evaluate(self, *, through: int, go_live: int, load_start: str, expect_rows: int) -> dict:
        return self.client.call({"op": "evaluate", "pipeline": self.spec.id, "through": int(through),
                                 "go_live": int(go_live), "load_start": load_start, "expect_rows": int(expect_rows)})

    @property
    def ready(self) -> bool:
        return self.client.alive and self.rows is not None

    def close(self):
        self.client.close()
        self.rows = None


# ── 交易記錄（只追加；按上游意圖編號去重）────────────────────────
def trade_key(row: dict) -> str:
    return f"{row['入場時間']}|{row['方向']}|{row.get('持倉編號', '1')}"


class TradeLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.rows: dict[str, dict] = {}
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        with self.path.open("r+b") as stream:
            data = stream.read()
            if data and not data.endswith(b"\n"):
                keep = data.rfind(b"\n") + 1
                stream.truncate(keep)
                stream.flush()
                os.fsync(stream.fileno())
                data = data[:keep]
        for line in data.splitlines():
            record = json.loads(line.decode("utf-8"))
            self.rows[record["key"]] = record["row"]

    def reconcile(self, trades: list[dict], go_live: pd.Timestamp):
        """(新平倉交易, 不一致原因或 None)。入場早於上線時刻者照上游口徑不入帳。"""
        current = {}
        for row in trades:
            if pd.Timestamp(row["入場時間"]) >= go_live:
                current[trade_key(row)] = row
        for key, row in self.rows.items():
            if key not in current:
                return [], f"重算結果少了已記交易 {key}（數據或引擎與先前不同），不改已記交易"
            if current[key] != row:
                return [], f"重算結果與已記交易 {key} 不同（數據或引擎與先前不同），不改已記交易"
        return [row for key, row in current.items() if key not in self.rows], None

    def append(self, row: dict, *, as_of_bar: str, through: str):
        key = trade_key(row)
        payload = (json.dumps({"key": key, "as_of_bar": as_of_bar, "through": through, "row": row},
                              ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            if os.write(fd, payload) != len(payload):
                raise OSError("交易記錄寫入不完整")
            os.fsync(fd)
        finally:
            os.close(fd)
        self.rows[key] = row


# ── 單條管道 ──────────────────────────────────────────
# ── 斷網錯過（主K線設計 §15）──────────────────────────
def _leg_ids(book: dict | None) -> set:
    if not book or book.get("status") != "ok":
        return set()
    return {leg["leg_id"] for leg in (book.get("positions") or []) + (book.get("pending") or [])}


def last_ok_book(path: Path) -> dict | None:
    """targets.jsonl 裡最後一份 status=ok 的目標（網關手上真正有的就是它）；只在斷網判定根才讀。"""
    from .target_book import decode_book
    if not path.exists():
        return None
    for line in reversed(path.read_bytes().splitlines()):
        try:
            book = decode_book(line.decode("utf-8"))
        except Exception:                 # 檔尾半行（讀取端截掉的那種）
            continue
        if book.get("status") == "ok":
            return book
    return None


def _suppressed(leg_id: str, missed: set) -> bool:
    """錯過的 leg 本身，以及它的分批段（:x／:r）與加倉腿（.p）。"""
    return leg_id in missed or any(leg_id.startswith(m + ":") or leg_id.startswith(m + ".") for m in missed)


class OutageMisses:
    """fx-next 的「斷網錯過」：記哪些 leg 因判定根收盤時斷網而沒新增（之後也一直不補）。

    檔案 ``<lane>/<管道>/outage_misses.jsonl``，每行 {as_of_bar, leg_id, book: positions|pending, side, type,
    price, recorded_at}；在寫目標之前追加（崩潰後重算同一根 ⟹ 按 (as_of_bar, leg_id) 去重，結果不變）。"""

    def __init__(self, path: Path):
        self.path = path
        self.rows = []
        if path.exists():
            data = path.read_bytes()
            for line in data[:data.rfind(b"\n") + 1].splitlines():
                self.rows.append(json.loads(line))
        self.keys = {(r["as_of_bar"], r["leg_id"]) for r in self.rows}
        self.ids = {r["leg_id"] for r in self.rows}

    def append(self, row: dict):
        if (row["as_of_bar"], row["leg_id"]) in self.keys:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "ab") as stream:
            stream.write((json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        self.rows.append(row)
        self.keys.add((row["as_of_bar"], row["leg_id"]))
        self.ids.add(row["leg_id"])

    def summary(self) -> dict | None:
        if not self.rows:
            return None
        last = self.rows[-1]
        return {"count": len(self.rows), "last": {k: last.get(k) for k in ("as_of_bar", "leg_id", "side", "type",
                                                                          "price")}}


def apply_outage(book: dict, *, outage: bool, previous: dict | None, misses: OutageMisses, recorded_at) -> list:
    """同一判據套到 fx-next 的目標：判定根收盤時斷網 ⟹ 上一份 ok 目標裡沒有的 leg（新倉、新掛單）不新增，
    記一筆斷網錯過；已錯過的 leg 之後各份也一直不列（錯過的不補下）。既有的照列。回傳本次新記的錯過。

    book 就地修改（重算 intent_sha256 並校驗）；status 不是 ok 的原樣不動。"""
    from .target_book import intent_sha256, validate
    if book.get("status") != "ok":
        return []
    new = []
    if outage:
        existing = _leg_ids(previous)
        for where in ("positions", "pending"):
            for leg in book[where]:
                lid = leg["leg_id"]
                if lid in existing or _suppressed(lid, misses.ids):
                    continue
                price = leg.get("price") if where == "pending" else leg.get("entry_price")
                new.append({"as_of_bar": book["as_of_bar"], "leg_id": lid, "book": where, "side": leg["side"],
                            "type": leg.get("type") if where == "pending" else "market",
                            "price": price, "recorded_at": iso(recorded_at)})
        for row in new:
            misses.append(row)
    if not misses.ids:
        return new
    kept = {where: [leg for leg in book[where] if not _suppressed(leg["leg_id"], misses.ids)]
            for where in ("positions", "pending")}
    if any(len(kept[w]) != len(book[w]) for w in kept):
        book.update(kept)
        book["intent_sha256"] = intent_sha256(book)
        validate(book)
    return new


def iso(value) -> str:
    return pd.Timestamp(value).isoformat()


class FxNextLane:
    def __init__(self, spec, *, root: Path, recorder: TargetRecorder, feed: MarketFeed, evaluator_factory,
                 clock=None, log=None, now_fn=None):
        self.spec, self.recorder, self.feed = spec, recorder, feed
        self.dir = Path(root) / spec.id
        self.evaluator_factory = evaluator_factory
        self.evaluator = None
        self.clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        self.log = log or (lambda msg: print(f"{spec.id}：{msg}", file=sys.stderr, flush=True))
        self.frame = None
        self.n_warmup = 0
        self.trades = None
        self.misses = None
        self.retry_at = 0.0
        self.period_s = TIMEFRAME_MINUTES[spec.timeframe] * 60 if spec.timeframe in TIMEFRAME_MINUTES else 0
        self.collision = None             # 與我方影子管道同名（共用目標單目錄）⟹ 暫停，見 run()
        self.status = {"pipeline": spec.id, "test": spec.test, "symbol": spec.symbol, "source": spec.source,
                       "decision_timeframe": spec.timeframe, "go_live_utc": spec.go_live.isoformat(),
                       "strategy_id": spec.strategy_id if spec.rule_sha256 else None, "state": "starting",
                       "reason": None, "cycles": 0, "books": 0, "max_cycle_s": None, "last_cycle_s": None,
                       "slow_cycles": 0}

    @property
    def go_live_min(self) -> int:
        return _minute(self.spec.go_live)

    @property
    def load_start(self) -> pd.Timestamp:
        local = self.spec.go_live.tz_convert(NY)
        day = local.normalize().tz_localize(None) + pd.Timedelta(days=1 if local.hour >= 17 else 0)
        return (day - pd.Timedelta(days=self.spec.warmup_days)).tz_localize("UTC")

    # ---------------------------------------------------- 狀態
    def _set(self, state, reason=None, **extra):
        changed = state != self.status.get("state") or reason != self.status.get("reason")
        self.status.update(state=state, reason=reason, **extra)
        if changed and state in ("paused", "error", "gap", "warmup_incomplete"):
            self.log(f"{state}：{reason}")

    def write_status(self):
        last = self.recorder.last(self.spec.id) if self.spec.problem is None else None
        self.status.update(updated_at=self.clock().isoformat(),
                           last_book={k: last[k] for k in ("seq", "as_of_bar", "valid_until", "status",
                                                          "invalid_reason", "intent_sha256")} if last else None,
                           last_positions=len(last["positions"]) if last and last["positions"] is not None else None,
                           trades=len(self.trades.rows) if self.trades is not None else None,
                           bars=len(self.frame) if self.frame is not None else None, warmup_bars=self.n_warmup)
        try:
            _atomic_json(self.dir / "status.json", self.status)
        except OSError as exc:
            self.log(f"狀態檔寫入失敗：{exc}")

    def close(self):
        if self.evaluator is not None:
            self.evaluator.close()
            self.evaluator = None

    # ---------------------------------------------------- 暖機快照與已接收分鐘
    def _ensure_warmup(self, now: pd.Timestamp) -> bool:
        init_path = self.dir / "init.json"
        warm_path = self.dir / "warmup.parquet"
        expect = {"go_live_utc": self.spec.go_live.isoformat(), "load_start_utc": self.load_start.isoformat(),
                  "warmup_days": self.spec.warmup_days, "symbol": self.spec.symbol, "source": self.spec.source,
                  "decision_timeframe": self.spec.timeframe}
        if init_path.exists():
            init = json.loads(init_path.read_text(encoding="utf-8"))
            diff = [k for k, v in expect.items() if init.get(k) != v]
            if diff:
                self._set("paused", f"登記的 {', '.join(diff)} 與已上線的快照不同；改登記需另開管道代號")
                return False
            if not warm_path.exists() or _sha_file(warm_path) != init["warmup_sha256"]:
                self._set("paused", "暖機快照遺失或被改動（sha256 不符），不自動重建")
                return False
            if self.frame is None:
                warm = _norm_bars(pd.read_parquet(warm_path))
                self.n_warmup = len(warm)
                self.frame = pd.concat([warm, self._load_live()], ignore_index=True)
            return True
        if now < self.spec.go_live:
            self._set("waiting", f"未到上線時刻 {self.spec.go_live.isoformat()}")
            return False
        warm = self.feed.history(self.spec.symbol, self.load_start, self.spec.go_live)
        if warm.empty:
            self._set("warmup_incomplete", "倉庫歷史 M1 沒有暖機區間的數據")
            return False
        last_expected = self.feed.last_expected_before(self.spec.source, self.spec.symbol, self.spec.go_live)
        if last_expected is not None and warm["time"].iloc[-1] < last_expected - pd.Timedelta(minutes=60):
            self._set("warmup_incomplete", f"倉庫歷史 M1 只到 {warm['time'].iloc[-1].isoformat()}，"
                                           f"未覆蓋上線前最後的交易時段（{last_expected.isoformat()}）")
            return False
        _atomic_parquet(warm, warm_path)
        init = dict(expect, warmup_sha256=_sha_file(warm_path), warmup_rows=len(warm),
                    warmup_first=warm["time"].iloc[0].isoformat(), warmup_last=warm["time"].iloc[-1].isoformat(),
                    frozen_at=self.clock().isoformat())
        _atomic_json(init_path, init)
        self.n_warmup = len(warm)
        self.frame = pd.concat([warm, self._load_live()], ignore_index=True)
        self.log(f"暖機快照已凍結：{len(warm)} 根 M1（{init['warmup_first']} 至 {init['warmup_last']}）")
        return True

    def _load_live(self) -> pd.DataFrame:
        days = sorted((self.dir / "bars").glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].parquet"))
        if not days:
            return _norm_bars(pd.DataFrame(columns=BAR_COLS))
        frame = _norm_bars(pd.concat([pd.read_parquet(p) for p in days], ignore_index=True))
        t = frame["time"]
        if (t < self.spec.go_live).any() or not t.is_monotonic_increasing or t.duplicated().any():
            raise ValueError("已接收的實時分鐘不連貫（早於上線、亂序或重複），拒絕續跑")
        return frame

    def _persist(self, new: pd.DataFrame):
        bars_dir = self.dir / "bars"
        for day, part in new.groupby(new["time"].dt.strftime("%Y-%m-%d"), sort=True):
            path = bars_dir / f"{day}.parquet"
            if path.exists():
                old = _norm_bars(pd.read_parquet(path))
                if not old.empty and old["time"].iloc[-1] >= part["time"].iloc[0]:
                    raise ValueError(f"{day} 已接收的分鐘與新分鐘重疊")
                part = pd.concat([old, part], ignore_index=True)
            _atomic_parquet(part.reset_index(drop=True), path)
            _crash_point("bars_day_written")

    def _admit(self, now: pd.Timestamp) -> int:
        live_part = self.frame.iloc[self.n_warmup:]
        cursor = self.spec.go_live if live_part.empty else live_part["time"].iloc[-1] + M1
        new, gap, state = self.feed.admit(self.spec.source, self.spec.symbol, cursor, now)
        self.status.update(feed_state=state, gap=None if gap is None else pd.Timestamp(gap).isoformat())
        if new.empty:
            return 0
        self._persist(new)
        _crash_point("bars_persisted")
        self.frame = pd.concat([self.frame, new], ignore_index=True)
        if self.evaluator is not None and self.evaluator.ready:
            try:
                self.evaluator.append(new)
            except (WorkerFailed, WorkerRequestError) as exc:
                self.log(f"工作端追加失敗，下次重新載入：{exc}")
                self.close()
        return len(new)

    # ---------------------------------------------------- 判定根
    def _ensure_evaluator(self):
        if self.evaluator is not None and self.evaluator.ready:
            return
        self.close()
        self.evaluator = self.evaluator_factory(self.spec)
        try:
            self.evaluator.init(self.frame)
        except Exception:
            self.close()
            raise
        info = self.evaluator.info
        self.status.update(worker={k: info.get(k) for k in ("pid", "python", "revision", "engine_code")})
        problems = worker_pin_problems(self.spec, info)
        if problems:
            self.close()
            raise PinMismatch("；".join(problems))

    def _evaluate_once(self, through: int) -> dict:
        """重跑一次；工作端死掉（或逾時）就重啟、重新載入全部分鐘再試一次，仍失敗才往上拋。"""
        for attempt in (1, 2):
            self._ensure_evaluator()
            if _crash_due("worker_kill") and isinstance(self.evaluator, WorkerEvaluator):
                self.evaluator.client.proc.kill()           # 故障注入：模擬工作端被 kill -9
            try:
                return self.evaluator.evaluate(through=through, go_live=self.go_live_min,
                                               load_start=self.load_start.date().isoformat(),
                                               expect_rows=len(self.frame))
            except (WorkerFailed, WorkerRequestError) as exc:
                if isinstance(exc, WorkerRequestError) and exc.code not in ("ROWS_MISMATCH", "NOT_INITIALISED"):
                    raise
                self.close()
                self.status["worker_restarts"] = self.status.get("worker_restarts", 0) + 1
                self.log(f"工作端失效，重啟後重算（第 {attempt} 次）：{exc}")
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    def _engine_version(self) -> tuple[str, dict | None]:
        info = self.evaluator.info
        code = info.get("engine_code_sha256") or ""
        version = (f"fx-next@{self.spec.upstream_revision[:12]}+lock.{self.spec.lock_sha256[:12]}"
                   f"+code.{code[:12] or 'unknown'}")
        fp = ({"code_sha256": code, "sheet_sha256": self.spec.rule_sha256}
              if len(code) == 64 and all(c in "0123456789abcdef" for c in code) else None)
        return version, fp

    def _evaluate_pending(self, stop) -> int:
        last = self.recorder.last(self.spec.id)
        after = None if last is None else _minute(last["as_of_bar"])
        minutes = _arrays(self.frame[["time", *PRICE_FIELDS]])[0]
        from ..shadow.execution import outage_mask
        flagged = (outage_mask(self.frame[OUTAGE]) if OUTAGE in self.frame
                   else np.zeros(len(minutes), dtype=bool))
        events = decision_events(minutes, self.spec.timeframe, self.go_live_min, after)
        symbol_spec = self.feed.symbols[self.spec.symbol]
        recorded = 0
        for as_of, through, valid_until in events:
            if stop():
                break
            started = time.monotonic()
            ev = self._evaluate_once(through)
            cycle_s = time.monotonic() - started
            self._timing(cycle_s, ev.get("engine_s"))
            as_of_iso = pd.Timestamp(as_of * 60, unit="s", tz="UTC").isoformat()
            through_iso = pd.Timestamp(through * 60, unit="s", tz="UTC").isoformat()
            new_trades, invalid = self.trades.reconcile(ev["trades"], self.spec.go_live)
            if invalid is not None:
                self.log(invalid)
            for row in new_trades:
                self.trades.append(row, as_of_bar=as_of_iso, through=through_iso)
                _crash_point("trade_appended")
            last = self.recorder.last(self.spec.id)
            version, fingerprint = self._engine_version()
            book, skipped = build_book(None if invalid else ev, spec=self.spec, symbol_spec=symbol_spec,
                                       seq=1 if last is None else last["seq"] + 1,
                                       as_of_bar=pd.Timestamp(as_of * 60, unit="s", tz="UTC"),
                                       valid_until=pd.Timestamp(valid_until * 60, unit="s", tz="UTC"),
                                       recorded_at=self.clock(), engine_version=version, fingerprint=fingerprint,
                                       invalid_reason=invalid)
            # 判據（與影子同）：判定根最後一分鐘（B − 1）帶 network_outage ⟹ 不新增持倉與掛單。
            k = int(np.searchsorted(minutes, as_of - 1))
            outage = bool(k < len(minutes) and minutes[k] == as_of - 1 and flagged[k])
            previous = None
            if outage:
                previous = last if last is not None and last.get("status") == "ok" else \
                    last_ok_book(self.recorder.path(self.spec.id))
            missed = apply_outage(book, outage=outage, previous=previous, misses=self.misses,
                                  recorded_at=self.clock())
            if missed:
                self.status["network_outage_misses"] = self.misses.summary()
                self.log("斷網錯過：" + "、".join(f"{r['leg_id']}（{r['side']}）" for r in missed))
            if _crash_due("book_partial"):
                from .target_book import encode_book
                payload = (encode_book(book) + "\n").encode("utf-8")
                path = self.recorder.path(self.spec.id)
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "ab") as f:
                    f.write(payload[: len(payload) // 2])
                    f.flush()
                    os.fsync(f.fileno())
                os.kill(os.getpid(), signal.SIGKILL)
            self.recorder.append_book(book)
            _crash_point("book_appended")
            recorded += 1
            self.status.update(books=self.status["books"] + 1, last_through=through_iso,
                               skipped_pre_go_live_positions=skipped, cycles=self.status["cycles"] + 1)
        return recorded

    def _timing(self, cycle_s: float, engine_s):
        self.status["last_cycle_s"] = round(cycle_s, 3)
        self.status["last_engine_s"] = engine_s
        self.status["max_cycle_s"] = round(max(cycle_s, self.status.get("max_cycle_s") or 0.0), 3)
        if self.period_s and cycle_s > self.period_s / 2:
            self.status["slow_cycles"] += 1
            self.log(f"單次重跑耗時 {cycle_s:.1f} 秒，超過判定週期一半（{self.period_s / 2:.0f} 秒）")

    # ---------------------------------------------------- 一輪
    def step(self, now: pd.Timestamp, pins: dict, stop=lambda: False) -> int:
        """一輪：查版本釘子 → 暖機快照 → 接收新分鐘 → 逐根判定根記目標。回傳本輪新增的分鐘＋目標數（0＝無進展）。"""
        problems = pin_problems(self.spec, pins)
        if self.collision:
            problems = [self.collision, *problems]
        if problems:
            self.close()
            self._set("paused", "；".join(problems))
            return 0
        if time.monotonic() < self.retry_at:
            return 0
        try:
            if not self._ensure_warmup(now):
                self.close()
                return 0
            if self.trades is None:
                self.trades = TradeLog(self.dir / "trades.jsonl")
            if self.misses is None:
                self.misses = OutageMisses(self.dir / MISSES_FILE)
                self.status["network_outage_misses"] = self.misses.summary()
            admitted = self._admit(now)
            books = self._evaluate_pending(stop)
        except PinMismatch as exc:
            self.close()
            self.retry_at = time.monotonic() + PIN_RETRY_S
            self._set("paused", str(exc))
            return 0
        except (WorkerFailed, WorkerRequestError, fnb.BackendUnavailable) as exc:
            self.close()
            self.retry_at = time.monotonic() + RETRY_AFTER_S
            self._set("error", f"{type(exc).__name__}: {exc}")
            return 0
        state = self.status.get("feed_state") or "current"
        self._set(state, f"缺口起點 {self.status.get('gap')}" if state == "gap" else None)
        return admitted + books

    def fail(self, exc: BaseException):
        self.close()
        self.retry_at = time.monotonic() + RETRY_AFTER_S
        self._set("error", f"{type(exc).__name__}: {exc}")


# ── 驅動 ──────────────────────────────────────────────
class LaneLocked(RuntimeError):
    pass


def run(*, once: bool = False, poll_seconds: float | None = None, now=None, registry: Path | None = None,
        settings: dict | None = None, feed: MarketFeed | None = None, evaluator_factory=None,
        stop_flag: list | None = None) -> dict:
    """長駐主循環。once=True：處理到沒有新進展就結束（測試、補跑用）。now：固定時鐘（測試用）。"""
    settings = config.settings() if settings is None else settings
    opts = lane_settings(settings)
    root = lane_root(settings)
    root.mkdir(parents=True, exist_ok=True)
    lock = open(root / ".lane.lock", "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise LaneLocked(f"另一個 fx-next lane 正在使用 {root}") from None
    stop_flag = stop_flag if stop_flag is not None else [False]
    previous = {}
    if threading_main():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, lambda *_: stop_flag.__setitem__(0, True))
    backend = fnb.backend_settings(settings)
    fixed_now = None if now is None else pd.Timestamp(now)
    clock = (lambda: fixed_now) if fixed_now is not None else (lambda: pd.Timestamp.now(tz="UTC"))
    feed = feed if feed is not None else MarketFeed.from_settings(settings)
    recorder = TargetRecorder(targets_root(root, settings))
    workdir = root / "_worker"
    workdir.mkdir(parents=True, exist_ok=True)
    factory = evaluator_factory or (lambda spec: WorkerEvaluator(spec, backend, workdir=workdir,
                                                                  timeout_s=opts["request_timeout_s"]))
    lanes = [FxNextLane(spec, root=root, recorder=recorder, feed=feed, evaluator_factory=factory, clock=clock)
             for spec in load_registry(registry, settings)]
    _mark_collisions(lanes, settings)
    poll = opts["poll_seconds"] if poll_seconds is None else float(poll_seconds)
    stop = lambda: stop_flag[0]  # noqa: E731
    from .paper_compare import Scheduler
    compare_sched = Scheduler()           # 紙上對照（P5）：有新判定根、距上次滿一小時才重跑；在背景線程跑，不擋目標發布
    try:
        while not stop():
            pins = upstream_pins(backend["upstream_root"])
            progress = 0
            for lane in lanes:
                if stop():
                    break
                try:
                    progress += lane.step(clock(), pins, stop)
                except Exception as exc:          # 一條管道出錯不影響其他管道
                    lane.fail(exc)
                lane.write_status()
            for lane in lanes:
                if stop() or not lane.spec.compare or lane.spec.problem:
                    continue
                try:
                    last = recorder.last(lane.spec.id)
                    compare_sched.maybe_run(lane.spec, clock(), last_seq=None if last is None else last["seq"],
                                            settings=settings)
                except Exception as exc:          # 對照出錯只記日誌，不影響 lane
                    lane.log(f"紙上對照排程出錯：{type(exc).__name__}: {exc}")
            _atomic_json(root / "lane.json", {"pid": os.getpid(), "heartbeat": clock().isoformat(),
                                              "wall_clock": pd.Timestamp.now(tz="UTC").isoformat(),
                                              "pipelines": [lane.spec.id for lane in lanes],
                                              "upstream": pins})
            if once and progress == 0:
                break
            if not once:
                deadline = time.monotonic() + poll
                while not stop() and time.monotonic() < deadline:
                    time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    finally:
        compare_sched.wait(None if once else 5.0)   # 補跑模式等對照跑完；長駐模式不為它拖延關閉（寫入是原子的）
        for lane in lanes:
            lane.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        lock.close()
    return {lane.spec.id: dict(lane.status) for lane in lanes}


def _mark_collisions(lanes, settings: dict):
    """fx-next 管道代號與我方影子管道撞名（兩者的目標單共用 live_targets 命名空間）⟹ 那條管道暫停並寫明原因。
    寫入端（TargetRecorder）另按檔內已記的引擎把關；這裡是在第一份寫入之前就擋下。"""
    from ..shadow.runner import journal_root
    try:
        shadow = journal_root(settings)
    except Exception:                     # noqa: BLE001 — 讀不到影子根就只靠寫入端把關
        return
    for lane in lanes:
        if lane.spec.problem is None and (shadow / lane.spec.id).is_dir():
            lane.collision = (f"管道代號 {lane.spec.id} 與影子管道撞名（{shadow / lane.spec.id}）："
                              "兩者共用目標單目錄，須另開管道代號")


def threading_main() -> bool:
    import threading
    return threading.current_thread() is threading.main_thread()


def read_status(settings: dict | None = None, registry: Path | None = None) -> dict:
    settings = config.settings() if settings is None else settings
    root = lane_root(settings)
    recorder = TargetRecorder(targets_root(root, settings))
    out = {"root": str(root), "targets_root": str(recorder.root), "lane": None, "pipelines": []}
    try:
        out["lane"] = json.loads((root / "lane.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    for spec in load_registry(registry, settings):
        row = {"id": spec.id, "test": spec.test, "problem": spec.problem}
        try:
            row["status"] = json.loads((root / spec.id / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            row["status"] = None
        out["pipelines"].append(row)
    return out
