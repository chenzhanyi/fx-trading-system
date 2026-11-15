"""Configure isolated pipelines, consume finalized M1s, and reconcile recorded execution."""
from __future__ import annotations

import hashlib
import base64
import json
import math
import os
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from ..backtest import CostModel, Sizing
from ..backtest.costs import check_spec
from ..backtest.gate import M1_STEP
from ..bridge.livestore import SOURCE_RE, SYMBOL_RE, LiveStore
from ..data import config
from ..data.quality import open_mask
from ..stratgen.freeze import deps_sha256, freeze_status, read_freeze
from ..stratgen.sheet import SHEET_NAME, TIMEFRAMES, parse
from .execution import BAR_COLUMNS, ForwardExecution
from .journal import Journal, encode
from .remote import RemoteError, RemoteWorker

ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")


def now_utc():
    return pd.Timestamp.now(tz="UTC")


def journal_root(settings: dict | None = None) -> Path:
    settings = config.settings() if settings is None else settings
    root = Path(os.environ.get("FX_SHADOW_DIR") or (settings.get("shadow") or {}).get("directory", "data/shadow"))
    return config.ROOT / root


def journal_for(root: Path, name: str) -> Journal:
    if not ID_RE.fullmatch(name or ""):
        raise ValueError("管道代號須為 1–48 個小寫英數字、底線或連字號，且以英數字開頭")
    directory = root / name
    if directory.is_symlink():
        raise ValueError("影子管道不能是符號連結")
    return Journal(directory)


def journals(root: Path):
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if ID_RE.fullmatch(path.name) and not path.is_symlink() and (path / "ledger.sqlite3").is_file():
                yield Journal(path)


def check_registrable(code_dir: Path, symbols, *, expected_version: int | None = None):
    """The freeze/engine/spec rules a strategy must meet before any shadow pipeline is created.

    Shared by manual registration and automatic enrolment; raises ValueError with the reason.
    Returns (freeze_status, current freeze entry, symbol, timeframe).
    """
    frozen = freeze_status(code_dir)
    if frozen["status"] != "frozen" or not frozen["code_sha256"] or not frozen["sheet_sha256"]:
        raise ValueError(f"{code_dir.name} 須有與凍結版本一致的規則單及程式")
    if frozen.get("deps_changed"):
        raise ValueError(f"{code_dir.name} 凍結後引擎有變更，請先執行 strategy verify 確認成交一致")
    current = read_freeze(code_dir)["current"]
    if expected_version is not None and current.get("version") != expected_version:
        raise ValueError("策略目前的凍結版本已變更，請刷新後重試")
    sheet = parse(code_dir / SHEET_NAME)
    symbol = sheet.info.get("品種", (0, ""))[1]
    timeframe = sheet.info.get("判定週期", (0, ""))[1]
    if symbol not in symbols or timeframe not in TIMEFRAMES:
        raise ValueError("凍結規則單的品種或判定週期未受支援")
    check_spec(symbol, symbols[symbol])
    if not symbols[symbol].get("session"):
        raise ValueError(f"{symbol} 缺少交易時段")
    return frozen, current, symbol, timeframe


def register(root: Path, name: str, code_dir: Path, source: str, *, symbols, cost: CostModel, sizing: Sizing,
             initial_balance: float, warmup_days: int, simulated: bool = False, now=None, source_digits=None,
             expected_version: int | None = None):
    from ..strategies.loader import CODE_RE

    journal = journal_for(root, name)
    if journal.directory.exists():
        raise ValueError(f"管道 {name} 已存在")
    if not SOURCE_RE.fullmatch(source or ""):
        raise ValueError("行情來源代號不合法")
    symbols = _source_digits(symbols, source, {} if source_digits is None else source_digits)
    if not CODE_RE.fullmatch(code_dir.name):
        raise ValueError("策略代號不合法")
    if not math.isfinite(initial_balance) or initial_balance <= 0 or warmup_days < 0:
        raise ValueError("初始資金須為正數，暖機天數不得為負")
    sizing_value = sizing.lots if sizing.mode == "fixed" else sizing.risk_pct
    costs = [cost.slippage_pips, *([cost.spread_pips] if cost.mode == "fixed" else [])]
    if not math.isfinite(sizing_value) or sizing_value <= 0 or any(not math.isfinite(v) for v in costs):
        raise ValueError("手數或風險比例須為正數，成本須為有限數值")

    frozen, current, symbol, timeframe = check_registrable(code_dir, symbols, expected_version=expected_version)
    strategy_bytes = (code_dir / "strategy.py").read_bytes()
    if hashlib.sha256(strategy_bytes).hexdigest() != frozen["code_sha256"]:
        raise ValueError("註冊時策略檔案有變更，請重試")
    start = max(pd.to_datetime(now if now is not None else now_utc(), utc=True),
                pd.to_datetime(current.get("frozen_at") or current["date"], utc=True)).ceil("min")
    settings = {"id": name, "strategy": code_dir.name, "version": frozen["version"], "source": source,
                "symbol": symbol, "timeframe": timeframe, "start": start, "simulated": simulated,
                "spec": symbols[symbol], "initial_balance": initial_balance, "warmup_days": warmup_days,
                "cost": vars(cost), "sizing": vars(sizing), "code_sha256": frozen["code_sha256"],
                "sheet_sha256": frozen["sheet_sha256"], "deps_sha256": deps_sha256()["combined"]}
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".new-", dir=root) as work:
        pending = Journal(Path(work) / name)
        pending.create(settings, strategy_bytes)
        pending.directory.rename(journal.directory)
    return journal


def _new_execution(journal: Journal, settings):
    from ..strategies.loader import load_class

    if deps_sha256()["combined"] != settings["deps_sha256"]:
        raise ValueError("引擎版本與影子賬本不同，請用原版本繼續，或另建管道")
    code = journal.strategy_bytes()
    if hashlib.sha256(code).hexdigest() != settings["code_sha256"]:
        raise ValueError("影子賬本的策略快照與凍結指紋不同")
    with TemporaryDirectory(prefix="fx-shadow-") as work:
        code_dir = Path(work) / settings["strategy"]
        code_dir.mkdir()
        (code_dir / "strategy.py").write_bytes(code)
        return ForwardExecution(settings, load_class(code_dir)())


def load_closures(entries):
    """Parse optional broker-specific exceptions to the regular trading session."""
    if not isinstance(entries, list):
        raise ValueError("shadow.closures 須為休市區間列表")
    closures = {}
    for index, entry in enumerate(entries, start=1):
        try:
            source, symbol = entry["source"], entry["symbol"]
            if not SOURCE_RE.fullmatch(source) or not SYMBOL_RE.fullmatch(symbol):
                raise ValueError
            start, end = pd.Timestamp(entry["start"]), pd.Timestamp(entry["end"])
            if start.tzinfo is None or end.tzinfo is None:
                raise ValueError
            start, end = start.tz_convert("UTC"), end.tz_convert("UTC")
            if start != start.floor("min") or end != end.floor("min") or end <= start:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError(f"shadow.closures 第 {index} 項須提供來源、品種及帶時區的整分鐘起止時間") from None
        closures.setdefault((source, symbol), []).append((start, end))
    return closures


def _expected(times, session, closures):
    expected = open_mask(times, session)
    for start, end in closures:
        expected &= (times < start) | (times >= end)
    return expected


def _first_expected(start, end, session, closures):
    # 空窗可能跨過幾個月，逐週找第一個應收的 M1。
    while start < end:
        stop = min(start + pd.Timedelta(weeks=1), end)
        minutes = pd.date_range(start, stop, freq="min", inclusive="left")
        expected = _expected(minutes, session, closures)
        if expected.any():
            return minutes[expected.argmax()]
        start = stop
    return None


def _source_digits(specs, source: str, overrides):
    """Return a copied symbol table with optional source-specific quote precision."""
    if not isinstance(overrides, dict):
        raise ValueError("shadow.source_digits 須為來源 → 品種 → 小數位數映射")
    for source_name, by_symbol in overrides.items():
        if not isinstance(source_name, str) or not SOURCE_RE.fullmatch(source_name) or not isinstance(by_symbol, dict):
            raise ValueError("shadow.source_digits 須為來源 → 品種 → 小數位數映射")
        for symbol, digits in by_symbol.items():
            if (not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or symbol not in specs
                    or isinstance(digits, bool) or not isinstance(digits, int) or not 0 <= digits <= 8):
                raise ValueError("shadow.source_digits 品種須受支援，小數位數須為 0–8 的整數")
    effective = {symbol: dict(spec) for symbol, spec in specs.items()}
    for symbol, digits in overrides.get(source, {}).items():
        effective[symbol]["digits"] = digits
    return effective


def _prefix(market, start, session, closures=()):
    """Stop at the first missing minute in the configured trading session."""
    if market.empty:
        return market, None
    minutes = pd.date_range(start, market["time"].iloc[-1], freq="min")
    missing = minutes[_expected(minutes, session, closures) & ~minutes.isin(market["time"])]
    if missing.empty:
        return market, None
    gap = missing[0]
    return market.loc[market["time"] < gap], gap


class Pipeline:
    def __init__(self, journal: Journal, live: LiveStore, *, closures=None, delay_s=180, host=None):
        self.journal, self.live = journal, live
        self.host = host
        self.remote = None
        self.remote_retry_at = 0.0
        saved = journal.read_snapshot(limit=-1, replay=True)
        self.config, self.status = saved["config"], saved["status"]
        self.ledgers = {kind: saved[kind] for kind in ("trades", "orders", "rejects")}
        self.start = pd.Timestamp(self.config["start"])
        self.closures = (closures or {}).get((self.config["source"], self.config["symbol"]), ())
        self.delay = pd.Timedelta(seconds=delay_s)
        self.market = saved["market"]
        self.execution = None if host is not None else _new_execution(journal, self.config)
        if host is None and not self.market.empty:
            self.execution.advance(self.market)
            if encode(self.execution.snapshot()) != encode(self.status["execution"]):
                raise ValueError("重放後的持倉或賬戶狀態與賬本不符")
            if any(encode(rows) != encode(saved[kind]) for kind, rows in self.execution.ledgers().items()):
                raise ValueError("重放後的成交、掛單或拒單紀錄與賬本不符")

    def tick(self, now=None):
        now = pd.to_datetime(now if now is not None else now_utc(), utc=True)
        settings = self.config
        session = settings["spec"]["session"]
        closed_before = now.floor("min")
        initial = self.market.empty
        cursor = self.start if initial else self.market["time"].iloc[-1] + M1_STEP
        warmup = self.start - pd.Timedelta(days=settings["warmup_days"])
        market = self.live.read(settings["source"], settings["symbol"], start=warmup if initial else cursor,
                                end=closed_before)
        market = market.assign(source=settings["source"]).rename(columns={"ticks": "volume"})[list(BAR_COLUMNS)]
        eligible, gap = _prefix(market.loc[market["time"] >= cursor], cursor, session, self.closures)
        status = {**self.status, "gap": gap}
        status.pop("error", None)
        status.pop("stale_since", None)
        if gap is not None:
            status["state"] = "gap"
        else:
            next_bar = cursor if eligible.empty else eligible["time"].iloc[-1] + M1_STEP
            overdue = _first_expected(next_bar, (now - self.delay).floor("min"), session, self.closures)
            if overdue is not None:
                status.update(state="stale", stale_since=overdue)
            elif not _expected(pd.DatetimeIndex([closed_before]), session, self.closures)[0]:
                status["state"] = "closed"
            else:
                status["state"] = "waiting" if initial and eligible.empty else "current"
        if eligible.empty:
            if encode(status) != encode(self.status):
                self.journal.set_status(status)
                self.status = status
            return

        admitted = pd.concat([market.loc[market["time"] < cursor], eligible], ignore_index=True) if initial else eligible
        combined = admitted if initial else pd.concat([self.market, admitted], ignore_index=True)
        offsets = {kind: len(rows) for kind, rows in self.ledgers.items()}
        remote_used = False
        if self.host is None:
            self.execution.advance(combined)
            ledgers = self.execution.ledgers()
            execution_state = self.execution.snapshot()
            executor = "mac"
        else:
            remote_rows = lambda frame: [json.loads(encode(row)) for row in frame.to_dict("records")]
            deltas = None
            if time.monotonic() >= self.remote_retry_at:
                try:
                    if self.remote is None:
                        self.remote = RemoteWorker(self.host)
                        existing = remote_rows(self.market) if not self.market.empty else []
                        response = self.remote.initialize(self.config,
                            base64.b64encode(self.journal.strategy_bytes()).decode("ascii"), existing)
                        if self.market.empty:
                            expected_counts = {kind: 0 for kind in self.ledgers}
                            replay_matches = isinstance(response.get("execution"), dict)
                        else:
                            expected_counts = {kind: len(rows) for kind, rows in self.ledgers.items()}
                            expected_execution = self.status.get("execution")
                            replay_matches = encode(response.get("execution")) == encode(expected_execution)
                        if (not replay_matches or response.get("counts") != expected_counts
                                or response.get("ledger_sha256") != _ledger_hashes(self.ledgers)):
                            raise RemoteError("worker_replay_mismatch")
                    result = self.remote.advance(self.config["id"], remote_rows(admitted))
                    deltas = result.get("ledgers")
                    if not isinstance(deltas, dict) or set(deltas) != set(self.ledgers):
                        raise RemoteError("invalid_worker_ledgers")
                    ledgers = {kind: [*self.ledgers[kind], *deltas[kind]] for kind in self.ledgers}
                    expected_counts = {kind: len(rows) for kind, rows in ledgers.items()}
                    if result.get("counts") != expected_counts:
                        raise RemoteError("worker_count_mismatch")
                    execution_state = result.get("execution")
                    if not isinstance(execution_state, dict):
                        raise RemoteError("invalid_worker_execution")
                    executor = self.host.id
                    remote_used = True
                except Exception:
                    if self.remote is not None:
                        self.remote.close()
                        self.remote = None
                    self.remote_retry_at = time.monotonic() + 60
                    # Rebuild from the last committed journal before processing locally.
                    if self.execution is None:
                        self.execution = _new_execution(self.journal, self.config)
                        if not self.market.empty:
                            self.execution.advance(self.market)
                            if (encode(self.execution.snapshot()) != encode(self.status.get("execution"))
                                    or any(encode(rows) != encode(self.ledgers[kind])
                                           for kind, rows in self.execution.ledgers().items())):
                                raise ValueError("重放後的持倉或賬本與已提交紀錄不符")
                    self.execution.advance(combined)
                    ledgers = self.execution.ledgers()
                    execution_state = self.execution.snapshot()
                    executor = "mac"
            else:
                if self.execution is None:
                    self.execution = _new_execution(self.journal, self.config)
                    if not self.market.empty:
                        self.execution.advance(self.market)
                        if (encode(self.execution.snapshot()) != encode(self.status.get("execution"))
                                or any(encode(rows) != encode(self.ledgers[kind])
                                       for kind, rows in self.execution.ledgers().items())):
                            raise ValueError("重放後的持倉或賬本與已提交紀錄不符")
                self.execution.advance(combined)
                ledgers = self.execution.ledgers()
                execution_state = self.execution.snapshot()
                executor = "mac"
        status.update(as_of=combined["time"].iloc[-1] + M1_STEP,
                      execution=execution_state,
                      m1_bars=self.status.get("m1_bars", 0) + len(eligible),
                      warmup_bars=len(combined) - self.status.get("m1_bars", 0) - len(eligible),
                      backfilled=self.status.get("backfilled", 0) + int(eligible["backfill"].sum()),
                      executor=executor)
        try:
            self.journal.commit(admitted, status, ledgers, offsets)
        except Exception:
            if self.remote is not None:
                self.remote.close()
                self.remote = None
            self.execution = None
            raise
        self.ledgers = ledgers
        self.market, self.status = combined, status
        if remote_used:
            self.execution = None

    def close(self):
        if self.remote is not None:
            self.remote.close()
            self.remote = None


def _ledger_hashes(ledgers):
    return {kind: hashlib.sha256(encode(rows).encode("utf-8")).hexdigest()
            for kind, rows in ledgers.items()}


def reconcile(journal: Journal):
    saved = journal.read_snapshot(limit=-1, replay=True)
    market = saved["market"]
    if market.empty:
        return {"passed": None, "message": "尚無影子行情可重放"}
    execution = _new_execution(journal, saved["config"])
    execution.advance(market)
    checks = {kind: encode(items) == encode(saved[kind]) for kind, items in execution.ledgers().items()}
    checks["state"] = encode(execution.snapshot()) == encode(saved["status"]["execution"])
    return {"passed": all(checks.values()), "checks": checks, "n_trades": len(saved["trades"]),
            "as_of": saved["status"]["as_of"]}
