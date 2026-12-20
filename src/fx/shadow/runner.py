"""Configure isolated pipelines, consume finalized M1s, and reconcile recorded execution."""
from __future__ import annotations

import hashlib
import base64
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from ..backtest import CostModel, Sizing
from ..backtest.costs import check_spec
from ..backtest.gate import M1_STEP
from ..bridge.livestore import PRICE_COLS, SOURCE_RE, SYMBOL_RE, LiveStore
from ..bridge.receiver import STATE_VERSION
from ..data import config
from ..data.quality import open_mask
from ..stratgen.freeze import deps_sha256, freeze_status, read_freeze
from ..stratgen.sheet import SHEET_NAME, TIMEFRAMES, parse
from .execution import (BAR_COLUMNS, OUTAGE, ForwardExecution, IncrementalAuditError, is_outage_miss,
                        outage_from_flags, incremental_options as _execution_incremental_options)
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


def registration_symbols() -> dict:
    """補上採集目錄。美元報價外匯沿用 EURUSD 的研究手數單位，不能用作券商合約。"""
    from ..bridge.collection import merged_symbols
    from ..data.history_catalog import FX_PAIRS

    configured = config.symbols()
    symbols = merged_symbols()
    template = configured.get("EURUSD", {})
    for name in FX_PAIRS:
        spec = symbols.get(name, {})
        if (name in configured or not spec.get("backtest_usd_ready") or spec.get("quote_currency") != "USD"
                or template.get("quote_currency") != "USD" or spec["pip_size"] != template.get("pip_size")):
            continue
        for field in ("contract_size", "min_lot", "lot_step", "pip_value_usd"):
            if field in template:
                spec.setdefault(field, template[field])
    symbols.update(configured)
    return symbols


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
             expected_version: int | None = None, source_run: str | None = None, expected_deps_sha256: str | None = None,
             expected_quote_digits: int | None = None):
    from ..strategies.loader import CODE_RE

    journal = journal_for(root, name)
    if journal.directory.exists():
        raise ValueError(f"管道 {name} 已存在")
    if not SOURCE_RE.fullmatch(source or ""):
        raise ValueError("行情來源代號不合法")
    symbols = _source_digits(symbols, source, source_digits)
    if not CODE_RE.fullmatch(code_dir.name):
        raise ValueError("策略代號不合法")
    if not math.isfinite(initial_balance) or initial_balance <= 0 or warmup_days < 0:
        raise ValueError("初始資金須為正數，暖機天數不得為負")
    sizing_value = sizing.lots if sizing.mode == "fixed" else sizing.risk_pct
    costs = [cost.slippage_pips, *([cost.spread_pips] if cost.mode == "fixed" else [])]
    if not math.isfinite(sizing_value) or sizing_value <= 0 or any(not math.isfinite(v) for v in costs):
        raise ValueError("手數或風險比例須為正數，成本須為有限數值")

    frozen, current, symbol, timeframe = check_registrable(code_dir, symbols, expected_version=expected_version)
    if expected_quote_digits is not None:
        digits = symbols[symbol].get("digits")
        if type(digits) is not int or digits != expected_quote_digits:
            reported = f"{digits} 位" if type(digits) is int else "未知"
            raise ValueError(f"行情來源 {source} 的報價精度為{reported}，與核對基準 {expected_quote_digits} 位不同。")
    cot_binding = current.get("cot_binding")
    if cot_binding is not None:
        # Resolve the immutable snapshot before creating any journal/reservation.
        # This makes missing or mismatched worker/local COT data a registration error.
        from ..strategies.loader import load_class, open_live_cot_store
        extension_sha = ((config.settings().get("screen_v2") or {}).get(
            "second_round_cot_extension_manifest_sha256"))
        if extension_sha is None:
            raise ValueError("新 COT 影子需設定已審核的歷史延伸 SHA，避免跨 2023 缺週")
        cot_store = open_live_cot_store(cot_binding, extension_manifest_sha256=extension_sha)
        load_class(code_dir, cot_binding=cot_binding, cot_store=cot_store)
    strategy_bytes = (code_dir / "strategy.py").read_bytes()
    if hashlib.sha256(strategy_bytes).hexdigest() != frozen["code_sha256"]:
        raise ValueError("註冊時策略檔案有變更，請重試")
    start = max(pd.to_datetime(now if now is not None else now_utc(), utc=True),
                pd.to_datetime(current.get("frozen_at") or current["date"], utc=True)).ceil("min")
    engine_hash = deps_sha256()["combined"]
    if expected_deps_sha256 is not None and engine_hash != expected_deps_sha256:
        raise ValueError("建立影子管道時成交引擎已變更，請重新核對來源回測")
    settings = {"id": name, "strategy": code_dir.name, "version": frozen["version"], "source": source,
                "symbol": symbol, "timeframe": timeframe, "start": start, "simulated": simulated,
                "spec": symbols[symbol], "initial_balance": initial_balance, "warmup_days": warmup_days,
                "cost": {k: v for k, v in vars(cost).items()
                         if (k not in {"commission_usd_per_lot", "trade_through_pips"} or v != 0.0)
                         and (k != "spread_floor_pips" or v is not None)},
                "sizing": vars(sizing), "code_sha256": frozen["code_sha256"],
                "sheet_sha256": frozen["sheet_sha256"], "deps_sha256": engine_hash}
    if source_run is not None:
        settings["source_run"] = source_run
    if cot_binding is not None:
        settings["cot_binding"] = cot_binding
        settings["cot_live_manifest_sha256"] = cot_store.live_manifest_sha256
        settings["cot_composite_manifest_sha256"] = cot_store.composite_manifest_sha256
        settings["cot_extension_manifest_sha256"] = getattr(cot_store, "extension_manifest_sha256", None)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".new-", dir=root) as work:
        pending = Journal(Path(work) / name)
        pending.create(settings, strategy_bytes)
        pending.directory.rename(journal.directory)
    return journal


def _new_execution(journal: Journal, settings):
    from ..strategies.loader import load_class, open_live_cot_store

    if deps_sha256()["combined"] != settings["deps_sha256"]:
        raise ValueError("引擎版本與影子賬本不同，請用原版本繼續，或另建管道")
    code = journal.strategy_bytes()
    if hashlib.sha256(code).hexdigest() != settings["code_sha256"]:
        raise ValueError("影子賬本的策略快照與凍結指紋不同")
    with TemporaryDirectory(prefix="fx-shadow-") as work:
        code_dir = Path(work) / settings["strategy"]
        code_dir.mkdir()
        (code_dir / "strategy.py").write_bytes(code)
        binding = settings.get("cot_binding")
        cot_options = {"index_sha256": settings.get("cot_live_manifest_sha256")}
        if settings.get("cot_extension_manifest_sha256") is not None:
            cot_options["extension_manifest_sha256"] = settings["cot_extension_manifest_sha256"]
        cot_store = (open_live_cot_store(binding, **cot_options)
                     if binding is not None else None)
        strategy = load_class(code_dir, cot_binding=binding, cot_store=cot_store)()
        enabled, _ = _execution_incremental_options(settings)
        if enabled:
            from .execution import make_execution
            return make_execution(settings, strategy)
        return ForwardExecution(settings, strategy)


def _replay_execution(execution, market, incremental=False):
    if incremental:
        execution.advance(market, replay=True)
    else:
        execution.advance(market)


def _remote_audit_error(exc):
    """Convert only the worker's typed audit error envelope into the local type."""
    if isinstance(exc, IncrementalAuditError):
        return exc
    marker = f"IncrementalAuditError: {IncrementalAuditError.PREFIX}"
    detail = str(exc)
    if detail.startswith(marker):
        return IncrementalAuditError(detail[len(marker):].strip())
    return None


def _with_runtime_options(settings, options):
    if options == {"incremental_bars": False, "incremental_bars_audit_every": 0}:
        return dict(settings)
    return {**settings, **options}


def _cot_evidence(execution, binding, settings=None):
    """Return replayable evidence for a COT shadow run, never mixing it into trade ledgers."""
    if binding is None:
        return None
    from ..data.cot_context import validate_cot_evidence
    strategy = getattr(execution, "strategy", None)
    evidence_fn = getattr(strategy, "cot_evidence", None)
    evidence = evidence_fn() if callable(evidence_fn) else None
    if evidence is None and getattr(execution, "n_decisions", 0) == 0:
        return None
    settings = settings or {}
    if not validate_cot_evidence(
            evidence, binding, require_live=binding.get("cot_live_feed_id") is not None,
            expected_live_manifest_sha256=settings.get("cot_live_manifest_sha256"),
            expected_extension_manifest_sha256=settings.get("cot_extension_manifest_sha256"),
            expected_composite_manifest_sha256=settings.get("cot_composite_manifest_sha256")):
        raise ValueError("影子 COT 逐決策證據缺失或與凍結來源不符")
    return evidence


def _check_cot_replay(execution, settings, status):
    binding = settings.get("cot_binding")
    if binding is not None:
        evidence = _cot_evidence(execution, binding, settings)
        previous = status.get("cot_evidence")
        if evidence is None and previous is None:
            return
        chain = evidence.get("decision_chain_sha256") if isinstance(evidence, dict) else None
        if (not isinstance(previous, dict)
                or chain != previous.get("decision_chain_sha256")):
            raise ValueError("影子 COT 重放決策或逐筆來源證據與已提交紀錄不一致")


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


def validate_source_digits(specs, overrides):
    """Validate the configured quote precision overrides shared by preview and registration."""
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise ValueError("shadow.source_digits 須為來源 → 品種 → 小數位數映射")
    for source_name, by_symbol in overrides.items():
        if not isinstance(source_name, str) or not SOURCE_RE.fullmatch(source_name) or not isinstance(by_symbol, dict):
            raise ValueError("shadow.source_digits 須為來源 → 品種 → 小數位數映射")
        for symbol, digits in by_symbol.items():
            if (not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or symbol not in specs
                    or isinstance(digits, bool) or not isinstance(digits, int) or not 0 <= digits <= 8):
                raise ValueError("shadow.source_digits 品種須受支援，小數位數須為 0–8 的整數")
    return overrides


def _source_digits(specs, source: str, overrides):
    """Return a copied symbol table with optional source-specific quote precision."""
    overrides = validate_source_digits(specs, overrides)
    effective = {symbol: dict(spec) for symbol, spec in specs.items()}
    for symbol, digits in overrides.get(source, {}).items():
        effective[symbol]["digits"] = digits
    return effective


class BrokerEmpty:
    """Read the receiver's confirmed broker-empty ranges ("source_empty") for one source+symbol.

    The receiver rewrites its state file with os.replace, so a read sees either the old or the new
    file. Anything unexpected (missing, half-written, other version, malformed entry) returns None,
    and the caller then treats every missing minute as unconfirmed (fail closed).
    """

    def __init__(self, state_file: Path):
        self.path = Path(state_file)

    def ranges(self, source: str, symbol: str):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
                return None
            raw = data["sources"][source]["symbols"][symbol].get("source_empty")
            if not isinstance(raw, list):
                return None
            out = []
            for item in raw:
                a, b = item
                if any(isinstance(v, bool) or not isinstance(v, int) for v in (a, b)) or b <= a:
                    return None
                out.append((a, b))
            return sorted(out)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def ranges_for_sources(self, sources, symbol: str):
        """A missing aggregate-feed minute is empty only if every source confirms it."""
        sources = tuple(dict.fromkeys(sources))
        if not sources:
            return None
        per_source = [self.ranges(source, symbol) for source in sources]
        if any(ranges is None for ranges in per_source):
            return None
        intersections = list(per_source[0] or ())
        for ranges in per_source[1:]:
            intersections = _intersect_ranges(intersections, ranges)
        return intersections

    def failover_proof(self, primary: str, backup: str, symbol: str, *, now, backup_stale_seconds):
        """Broker-empty proof for a failover route, with the stale-backup abstention.

        Both sources must confirm a missing minute (the intersection), except a minute that starts
        at or after the end of everything the backup has confirmed and that closed at least
        ``backup_stale_seconds`` before ``now``: the backup has stopped reporting, so it abstains and
        the primary's own confirmation decides. Returns None (fail closed) if either source's proof is
        unreadable; otherwise {"ranges", "both", "primary", "backup_until", "abstain_end"} in UTC
        seconds, where "ranges" is the both-sources part plus the primary-only part.
        """
        primary_ranges = self.ranges(primary, symbol)
        backup_ranges = self.ranges(backup, symbol)
        if primary_ranges is None or backup_ranges is None:
            return None
        both = _intersect_ranges(primary_ranges, backup_ranges)
        backup_until = max((b for _, b in backup_ranges), default=None)
        # A minute m abstains only if m + 60 <= abstain_end, i.e. it closed >= backup_stale_seconds ago.
        abstain_end = math.floor(pd.Timestamp(now).timestamp() - float(backup_stale_seconds))
        floor = backup_until if backup_until is not None else min((a for a, _ in primary_ranges), default=0)
        primary_only = [(max(a, floor), min(b, abstain_end)) for a, b in primary_ranges
                        if max(a, floor) < min(b, abstain_end)]
        return {"ranges": sorted([*both, *primary_only]), "both": both, "primary": primary_ranges,
                "backup_until": backup_until, "abstain_end": abstain_end,
                "backup_stale_seconds": float(backup_stale_seconds)}

    def ranges_for_route(self, primary: str, fallback: str, symbol: str, cutover):
        """Use primary empty proofs before cutover and fallback proofs from cutover onward."""
        cutover_s = int(pd.Timestamp(cutover).timestamp())
        result = []
        primary_ranges = self.ranges(primary, symbol)
        fallback_ranges = self.ranges(fallback, symbol)
        if primary_ranges is not None:
            result.extend((a, min(b, cutover_s)) for a, b in primary_ranges if a < cutover_s and a < min(b, cutover_s))
        if fallback_ranges is not None:
            result.extend((max(a, cutover_s), b) for a, b in fallback_ranges if b > cutover_s and max(a, cutover_s) < b)
        return sorted(result)


def _intersect_ranges(left, right):
    joined = []
    i = j = 0
    left, right = list(left or ()), list(right or ())
    while i < len(left) and j < len(right):
        start, end = max(left[i][0], right[j][0]), min(left[i][1], right[j][1])
        if start < end:
            joined.append((start, end))
        if left[i][1] <= right[j][1]:
            i += 1
        else:
            j += 1
    return joined


DEFAULT_BACKUP_STALE_SECONDS = 1800


def backup_stale_seconds(route) -> float:
    value = (route or {}).get("backup_stale_seconds")
    return DEFAULT_BACKUP_STALE_SECONDS if value is None else float(value)


def failover_confirmed(broker_empty, route, symbol, now):
    """(lazy broker-empty ranges callable or None, proof dict filled when it is called) for a failover route.

    Shared by the shadow runner and the fx-next lane so both admit the same minutes.
    """
    proof = {}
    if broker_empty is None:
        return None, proof
    if hasattr(broker_empty, "failover_proof"):
        def confirmed():
            result = broker_empty.failover_proof(route["primary"], route["backup"], symbol, now=now,
                                                 backup_stale_seconds=backup_stale_seconds(route))
            proof.clear()
            if result is None:
                return None
            proof.update(result)
            return result["ranges"]
        return confirmed, proof
    if hasattr(broker_empty, "ranges_for_sources"):
        return (lambda: broker_empty.ranges_for_sources((route["primary"], route["backup"]), symbol)), proof
    return None, proof


def _covered(ranges, second):
    return any(a <= second and second + 60 <= b for a, b in ranges or ())


def _failover_gap_reason(gap, missing_quotes, primary, proof):
    """Why a failover pipeline is held at ``gap`` (plain code; the page words it)."""
    stamp = pd.Timestamp(gap)
    invalid = missing_quotes.loc[pd.to_datetime(missing_quotes["time"], utc=True) == stamp]
    if not invalid.empty:
        return ("invalid_primary_quote" if (invalid["source"].astype(str) == primary).any()
                else "invalid_backup_quote"), None
    if not proof:
        return "unconfirmed", None
    second = int(stamp.timestamp())
    backup_behind = proof["backup_until"] is None or second >= proof["backup_until"]
    if _covered(proof["primary"], second):
        # Primary confirms the broker had no quote; only the backup's confirmation is missing.
        if backup_behind:
            return "waiting_backup", stamp + M1_STEP + pd.Timedelta(seconds=proof["backup_stale_seconds"])
        return "waiting_backup", None
    if backup_behind and second + 60 <= proof["abstain_end"]:
        return "backup_stale", None
    return "waiting_primary", None


def _merge(ranges, *, adjacent=True):
    out = []
    for a, b in sorted(ranges or ()):
        if out and (a < out[-1][1] or (adjacent and a == out[-1][1])):
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _iso_s(epoch: int) -> str:
    return pd.Timestamp(epoch, unit="s", tz="UTC").isoformat()


def _admit(market, start, session, closures=(), confirmed=None, *, blocked=(), preserve_range_boundaries=False):
    """Stop at the first missing in-session minute the receiver has not confirmed as broker-empty.

    Returns (eligible bars, first blocking minute or None, skipped runs). A missing minute is only
    passed over when ``confirmed()`` (called lazily, only if something is missing) returns ranges
    [a, b) in UTC seconds with a <= minute and minute + 60 <= b, and a later bar is adopted after it.
    """
    start = pd.Timestamp(start).as_unit("ns")
    blocked_times = pd.DatetimeIndex(pd.to_datetime(list(blocked), utc=True)).as_unit("ns")
    blocked_times = blocked_times[blocked_times >= start].unique().sort_values()
    if market.empty and blocked_times.empty:
        return market, None, []
    end_candidates = []
    if not market.empty:
        end_candidates.append(pd.Timestamp(market["time"].max()).as_unit("ns"))
    if not blocked_times.empty:
        end_candidates.append(blocked_times[-1])
    minutes = pd.date_range(start, max(end_candidates), freq="min").as_unit("ns")
    market_times = (pd.DatetimeIndex(pd.to_datetime(market["time"], utc=True)).as_unit("ns")
                    if "time" in market else pd.DatetimeIndex([], tz="UTC").as_unit("ns"))
    missing = minutes[_expected(minutes, session, closures) & ~minutes.isin(market_times)]
    if missing.empty:
        return market, None, []
    ranges = _merge(confirmed() if confirmed is not None else None,
                    adjacent=not preserve_range_boundaries)
    owner = np.full(len(missing), -1)
    if ranges:
        starts = np.array([a for a, _ in ranges], dtype="int64")
        ends = np.array([b for _, b in ranges], dtype="int64")
        missing_ns = missing.as_unit("ns").asi8
        secs = (missing_ns // 10**9).astype("int64")
        idx = np.searchsorted(starts, secs, side="right") - 1
        ok = (idx >= 0) & (ends[np.maximum(idx, 0)] >= secs + 60)
        owner = np.where(ok, idx, -1)
    # A bar whose bid/ask is unusable is not evidence that the broker had no quote.
    # Keep it blocking even if a source-empty interval happens to cover that minute.
    blocked_ns = {pd.Timestamp(value).as_unit("ns").value for value in blocked_times}
    if blocked_ns:
        owner[np.isin(missing.as_unit("ns").asi8, list(blocked_ns))] = -1
    blocking = np.flatnonzero(owner < 0)
    gap = missing[blocking[0]] if len(blocking) else None
    eligible = market if market.empty or gap is None else market.loc[market["time"] < gap]
    if eligible.empty:
        return eligible, gap, []
    last = eligible["time"].iloc[-1]
    keep = (owner >= 0) & (missing < last)
    skipped, run = [], None
    for minute, r in zip(missing[keep], owner[keep]):
        if run and r == run[2] and minute == run[1]:
            run[1] = minute + M1_STEP
        else:
            run = [minute, minute + M1_STEP, int(r)]
            skipped.append(run)
    return eligible, gap, [{"start": a, "end": b, "minutes": int((b - a) / M1_STEP),
                            "confirmed": [_iso_s(ranges[r][0]), _iso_s(ranges[r][1])]}
                           for a, b, r in skipped]


def _prefix(market, start, session, closures=()):
    """Stop at the first missing minute in the configured trading session."""
    eligible, gap, _ = _admit(market, start, session, closures)
    return eligible, gap


def _skip_summary(skips, late):
    out = {"ranges": len(skips), "minutes": sum(int(row["minutes"]) for row in skips),
           "last": ({k: skips[-1][k] for k in ("start", "end", "minutes")} if skips else None)}
    primary_only = sum(int(row["minutes"]) for row in skips if row.get("basis") == "source_empty_primary_only")
    if primary_only:
        out["primary_only_minutes"] = primary_only
    if late:
        out.update(late_count=len(late), late=sorted(late))
    return out


LATE_CHECK_WINDOW = pd.Timedelta(days=7)


def _outage_summary(previous, new_rows):
    """影子狀態裡的「斷網錯過」：累計筆數與最近一筆（信號時刻、方向、種類、原進場價或掛單價）。"""
    count = int((previous or {}).get("count") or 0) + len(new_rows)
    last = new_rows[-1]
    return {"count": count, "last": {"signal_time": pd.Timestamp(last["signal_time"]).isoformat(),
                                     "direction": last.get("direction"), "kind": last.get("kind"),
                                     "price": last.get("price")}}


def outage_misses(rejects) -> list:
    """拒單帳本裡的「斷網錯過」各筆（重放、頁面共用）。"""
    return [row for row in rejects or () if is_outage_miss(row)]


class Pipeline:
    def __init__(self, journal: Journal, live: LiveStore, *, closures=None, delay_s=180, host=None,
                 broker_empty: BrokerEmpty | None = None, incremental_bars=False,
                 incremental_bars_audit_every=0, targets=None, executor_label="mac"):
        self.journal, self.live = journal, live
        # 帳本狀態 executor 欄：Mac 本機推進記 "mac"；工作站影子進程（E2）記 "edge"。
        self.executor_label = executor_label
        # 目標持倉單輸出口（實盤並軌 P1，只記不送）：None ⟹ 不記。只讀已提交狀態，失敗不影響影子。
        self.targets = targets
        self.target_error = None
        self.host = host
        self.broker_empty = broker_empty
        self.late_checked = None
        self.remote = None
        self.remote_retry_at = 0.0
        saved = journal.read_snapshot(limit=-1, replay=True)
        self.config, self.status = saved["config"], saved["status"]
        self._raise_if_audit_failed()
        incremental_bars, incremental_bars_audit_every = _execution_incremental_options(
            {"incremental_bars": incremental_bars,
             "incremental_bars_audit_every": incremental_bars_audit_every})
        self.incremental_config = {"incremental_bars": incremental_bars,
                                  "incremental_bars_audit_every": incremental_bars_audit_every}
        if incremental_bars:
            self.incremental_config["incremental_bars_audit_rounds"] = self.status.get(
                "incremental_bars_audit_rounds", 0)
        self.ledgers = {kind: saved[kind] for kind in ("trades", "orders", "rejects")}
        self.start = pd.Timestamp(self.config["start"])
        self.closures = (closures or {}).get((self.config["source"], self.config["symbol"]), ())
        self.delay = pd.Timedelta(seconds=delay_s)
        self.market = saved["market"]
        self.skips = saved["skips"]
        self.switch_log = journal.directory / "feed_switches.jsonl"
        self.switch_stage = journal.directory / "feed_switches.pending.json"
        self.run_settings = _with_runtime_options(self.config, self.incremental_config)
        for field in ("cot_live_manifest_sha256", "cot_extension_manifest_sha256",
                      "cot_composite_manifest_sha256"):
            if self.status.get(field):
                self.run_settings[field] = self.status[field]
        self.execution = None if host is not None else _new_execution(journal, self.run_settings)
        if host is None and not self.market.empty:
            _replay_execution(self.execution, self.market, incremental=incremental_bars)
            if encode(self.execution.snapshot()) != encode(self.status["execution"]):
                raise ValueError("重放後的持倉或賬戶狀態與賬本不符")
            if any(encode(rows) != encode(saved[kind]) for kind, rows in self.execution.ledgers().items()):
                raise ValueError("重放後的成交、掛單或拒單紀錄與賬本不符")
            _check_cot_replay(self.execution, self.run_settings, self.status)
        # commit 之後、記目標之前崩潰的那一份：重啟時按已提交狀態補記（與最後一份相同就不記）。
        self._record_targets()

    def _record_targets(self):
        """把已提交的影子狀態記成目標持倉單。任何失敗只記錄、不拋出：影子是主，目標是次。"""
        if self.targets is None:
            return
        try:
            self.targets.record(self.config, self.status, self.market)
            self.target_error = None
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            if reason != self.target_error:
                print(f"{self.config.get('id')}：目標持倉單未記錄（影子不受影響）：{reason}",
                      file=sys.stderr, flush=True)
            self.target_error = reason

    def _candidate_advance(self, execution, market):
        try:
            execution.advance(market)
        except IncrementalAuditError as exc:
            if self.incremental_config["incremental_bars"]:
                self._latch_audit_error(exc)
            raise

    def _raise_if_audit_failed(self):
        diagnostic = self.status.get("error", "")
        if isinstance(diagnostic, str) and diagnostic.startswith(IncrementalAuditError.PREFIX):
            raise IncrementalAuditError(diagnostic[len(IncrementalAuditError.PREFIX):].strip())

    def _latch_audit_error(self, exc):
        detail = str(exc)
        _, committed = self.journal.info()
        status = {**committed, "state": "error", "error": detail}
        self.journal.set_status(status)
        self.status = status
        self.close()

    def _refresh_cot_index(self):
        binding = self.config.get("cot_binding")
        if binding is None:
            if hasattr(self, "incremental_config"):
                self.run_settings = _with_runtime_options(self.config, self.incremental_config)
            else:
                self.run_settings = self.config
            return
        from ..strategies.loader import open_live_cot_store, peek_live_cot_head_sha256

        current_head_sha = peek_live_cot_head_sha256(binding)
        extension_sha = (self.run_settings.get("cot_extension_manifest_sha256")
                        or self.config.get("cot_extension_manifest_sha256"))
        if (current_head_sha == self.run_settings.get("cot_live_manifest_sha256")
                and self.run_settings.get("cot_extension_manifest_sha256") == extension_sha):
            return

        cot_options = {}
        if extension_sha is not None:
            cot_options["extension_manifest_sha256"] = extension_sha
        latest = open_live_cot_store(binding, **cot_options)
        if (latest.live_manifest_sha256 == self.run_settings.get("cot_live_manifest_sha256")
                and latest.composite_manifest_sha256 == self.run_settings.get("cot_composite_manifest_sha256")):
            return
        refreshed = {**self.run_settings,
                     "cot_live_manifest_sha256": latest.live_manifest_sha256,
                     "cot_extension_manifest_sha256": getattr(latest, "extension_manifest_sha256", None),
                     "cot_composite_manifest_sha256": latest.composite_manifest_sha256}
        if self.host is None:
            replay = _new_execution(self.journal, refreshed)
            if not self.market.empty:
                _replay_execution(replay, self.market,
                                  incremental=_execution_incremental_options(refreshed)[0])
                if (encode(replay.snapshot()) != encode(self.status.get("execution"))
                        or any(encode(rows) != encode(self.ledgers[kind])
                               for kind, rows in replay.ledgers().items())):
                    raise ValueError("新 COT append index 重放後的成交或持倉與已提交記錄不同")
                _check_cot_replay(replay, refreshed, self.status)
            self.execution = replay
        else:
            if self.remote is not None:
                self.remote.close()
                self.remote = None
            self.remote_retry_at = 0.0
            self.execution = None
        self.run_settings = refreshed

    def _recover_switch_stage(self, committed):
        """Publish staged switch events only when their destination bars committed."""
        if not self.switch_stage.exists():
            return
        payload = json.loads(self.switch_stage.read_text(encoding="utf-8"))
        events = payload["events"]
        valid = []
        if not committed.empty:
            times = committed["time"]
            sources = committed["source"].astype(str)
            for event in events:
                timestamp = pd.Timestamp(event["time"])
                index = int(times.searchsorted(timestamp, side="left"))
                if (index > 0 and index < len(times) and times.iloc[index] == timestamp
                        and sources.iloc[index - 1] == event["from"]
                        and sources.iloc[index] == event["to"]):
                    valid.append(event)
        if valid:
            self._append_switches(valid)
        self.switch_stage.unlink()

    def _append_switches(self, events):
        existing = set()
        with self.switch_log.open("a+b") as stream:
            stream.seek(0)
            data = stream.read()
            complete_end = data.rfind(b"\n") + 1
            for line in data[:complete_end].splitlines():
                row = json.loads(line.decode("utf-8"))
                existing.add((row.get("time"), row.get("from"), row.get("to")))
            tail = data[complete_end:]
            stream.seek(0, os.SEEK_END)
            for row in events:
                key = (row["time"], row["from"], row["to"])
                if key not in existing:
                    encoded = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                    encoded = encoded.encode("utf-8")
                    if tail:
                        if not encoded.startswith(tail):
                            raise ValueError("feed switch JSONL has an incomplete record not matching staged events")
                        stream.write(encoded[len(tail):])
                        tail = b""
                    else:
                        stream.write(encoded)
                    existing.add(key)
            if tail:
                raise ValueError("feed switch JSONL has an incomplete record with no staged continuation")
            stream.flush()
            os.fsync(stream.fileno())

    def _stage_switches(self, events):
        if not events:
            return
        tmp = self.switch_stage.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump({"events": events}, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.switch_stage)

    def tick(self, now=None, *, market_end=None):
        self._raise_if_audit_failed()
        now = pd.to_datetime(now if now is not None else now_utc(), utc=True)
        self._recover_switch_stage(self.market)
        self._refresh_cot_index()
        settings = self.run_settings
        session = settings["spec"]["session"]
        route = (self.live.route_for(settings["symbol"])
                 if hasattr(self.live, "route_for") else None)
        active_failover = bool(route and route.get("enabled") and route.get("mode") == "failover"
                               and route.get("primary") == settings["source"])
        closed_before = now.floor("min")
        read_end = closed_before if market_end is None else min(
            closed_before, pd.to_datetime(market_end, utc=True).floor("min"))
        initial = self.market.empty
        cursor = self.start if initial else self.market["time"].iloc[-1] + M1_STEP
        warmup = self.start - pd.Timedelta(days=settings["warmup_days"])
        read_kwargs = {"start": warmup if initial else cursor, "end": read_end}
        if active_failover:
            read_kwargs["now"] = now
        market = self.live.read(settings["source"], settings["symbol"], **read_kwargs)
        waiting_since = market.attrs.pop("failover_waiting_since", None)
        if waiting_since is not None:
            waiting_since = pd.to_datetime(waiting_since, utc=True)
        if "source" not in market:
            market = market.assign(source=settings["source"])
        market = market.rename(columns={"ticks": "volume"})
        # 斷網旗標：只認本機主 K 線（master wrap 帶來的 master_flags；工作站＝工作站自己的 .edge/master）。
        # 旗標隨 K 線列入帳本（bar_row），之後的重放與核對只讀帳本，不再看任何主 K 線。
        if "master_flags" in market:
            market[OUTAGE] = pd.Series(outage_from_flags(market["master_flags"]), index=market.index, dtype=object)
        for column in BAR_COLUMNS:
            if column not in market:
                market[column] = None
        market = market[list(BAR_COLUMNS)]
        if "ask_rule" in market:
            market["ask_rule"] = market["ask_rule"].astype(str).replace({"nan": "unrecorded", "<NA>": "unrecorded"})
        for column in ("ask_spread_pts", "ask_reference_n", "point", "digits"):
            values = pd.to_numeric(market[column], errors="coerce").to_numpy(dtype=float, na_value=np.nan)
            market[column] = pd.Series([float(v) if np.isfinite(v) else None for v in values],
                                       index=market.index, dtype=object)
        sessions = market["ask_reference_sessions"]
        market["ask_reference_sessions"] = pd.Series(
            [None if pd.isna(v) else v for v in sessions], index=market.index, dtype=object)
        for column in ("ask_provenance", "ask_reference_bucket", "ask_observation_start_utc",
                       "ask_observation_end_utc", "ask_profile_sha256"):
            values = market[column]
            market[column] = pd.Series([None if pd.isna(value) else str(value) for value in values],
                                       index=market.index, dtype=object)
        price_columns = PRICE_COLS
        numeric_prices = market.loc[:, price_columns].apply(pd.to_numeric, errors="coerce")
        invalid_quotes = ~np.isfinite(numeric_prices.to_numpy(dtype=float, na_value=np.nan)).all(axis=1)
        missing_quotes = market.loc[invalid_quotes, ["time", "source", "ask_rule"]].copy()
        market = market.loc[~invalid_quotes].reset_index(drop=True)
        confirmed = None
        preserve_range_boundaries = False
        failover_proof = {}
        if self.broker_empty is not None:
            if active_failover:
                confirmed, failover_proof = failover_confirmed(self.broker_empty, route, settings["symbol"], now)
            elif (route and route.get("enabled") and route.get("mode") == "merged"
                    and route.get("primary") == settings["source"]
                    and hasattr(self.broker_empty, "ranges_for_route")):
                preserve_range_boundaries = True
                confirmed = lambda: self.broker_empty.ranges_for_route(
                    route["primary"], route["fallback"]["source"], settings["symbol"],
                    route["fallback"]["start_utc_inclusive"])
            else:
                sources = (self.live.sources_for(settings["source"], settings["symbol"])
                           if hasattr(self.live, "sources_for") else (settings["source"],))
                if len(sources) > 1 and hasattr(self.broker_empty, "ranges_for_sources"):
                    confirmed = lambda: self.broker_empty.ranges_for_sources(sources, settings["symbol"])
                else:
                    confirmed = lambda: self.broker_empty.ranges(settings["source"], settings["symbol"])
        admit_blocked = missing_quotes["time"]
        if waiting_since is not None:
            # Invalid later primary rows must not let _admit advance past a
            # backup minute that is still within failover grace.
            admit_blocked = admit_blocked.loc[admit_blocked < waiting_since]
        eligible, gap, skipped = _admit(market.loc[market["time"] >= cursor], cursor, session, self.closures,
                                        confirmed, blocked=admit_blocked,
                                        preserve_range_boundaries=preserve_range_boundaries)
        status = {**self.status, "gap": gap}
        status.pop("gap_reason", None)
        status.pop("gap_wait_until", None)
        if gap is not None and active_failover:
            reason, wait_until = _failover_gap_reason(gap, missing_quotes, settings["source"], failover_proof)
            status["gap_reason"] = reason
            if wait_until is not None:
                status["gap_wait_until"] = wait_until
        if len(missing_quotes):
            status["missing_quote_bars"] = [
                {"time": row.time.isoformat(), "source": str(row.source), "ask_rule": str(row.ask_rule)}
                for row in missing_quotes.tail(50).itertuples(index=False)]
        elif "missing_quote_bars" in status:
            status["missing_quote_bars"] = []
        status.pop("error", None)
        status.pop("stale_since", None)
        if self.skips and self.late_checked != closed_before:
            self.late_checked = closed_before
            late = self._late_bars(now, (status.get("broker_empty") or {}).get("late", []))
            if late is not None:
                status["broker_empty"] = _skip_summary(self.skips, late)
        if gap is not None:
            status["state"] = "gap"
        else:
            next_bar = cursor if eligible.empty else eligible["time"].iloc[-1] + M1_STEP
            stale_end = (now - self.delay).floor("min")
            if waiting_since is not None:
                stale_end = min(stale_end, waiting_since)
            overdue = _first_expected(next_bar, stale_end, session, self.closures)
            pending_wait = waiting_since is not None and next_bar >= waiting_since
            if overdue is not None:
                status.update(state="stale", stale_since=overdue)
            elif not _expected(pd.DatetimeIndex([closed_before]), session, self.closures)[0]:
                status["state"] = "closed"
            else:
                status["state"] = "waiting" if pending_wait or (initial and eligible.empty) else "current"
        if eligible.empty:
            if encode(status) != encode(self.status):
                self.journal.set_status(status)
                self.status = status
            return

        recorded = now.isoformat()
        new_skips = []
        for row in skipped:
            pieces = [row]
            cutover = None
            if (route and route.get("enabled") and route.get("mode") == "merged"
                    and route.get("primary") == settings["source"]):
                cutover = pd.Timestamp(route["fallback"]["start_utc_inclusive"])
                if row["start"] < cutover < row["end"]:
                    pieces = []
                    for a, b in ((row["start"], cutover), (cutover, row["end"])):
                        if a < b:
                            part = dict(row, start=a, end=b, minutes=int((b - a) / M1_STEP))
                            pieces.append(part)
            if active_failover and failover_proof:
                # Minutes from the end of the backup's confirmed coverage onward were admitted on
                # the primary's proof alone (the backup abstained): record them apart.
                until = failover_proof["backup_until"]
                boundary = (pd.Timestamp(until, unit="s", tz="UTC").ceil("min").as_unit(row["start"].unit)
                            if until is not None else row["start"])
                pieces = []
                for a, b, primary_only in ((row["start"], min(row["end"], boundary), False),
                                           (max(row["start"], boundary), row["end"], True)):
                    if a < b:
                        pieces.append(dict(row, start=a, end=b, minutes=int((b - a) / M1_STEP),
                                           _primary_only=primary_only))
            for part in pieces:
                source = settings["source"]
                if cutover is not None and part["start"] >= cutover:
                    source = route["fallback"]["source"]
                primary_only = part.pop("_primary_only", False)
                record = {**part, "start": part["start"].isoformat(), "end": part["end"].isoformat(),
                          "basis": "source_empty_primary_only" if primary_only else "source_empty",
                          "authority_source": source, "recorded_at": recorded}
                if primary_only:
                    until = failover_proof["backup_until"]
                    record.update(backup_source=route["backup"],
                                  backup_confirmed_until=None if until is None else _iso_s(until),
                                  backup_stale_seconds=failover_proof["backup_stale_seconds"])
                new_skips.append(record)
        if new_skips:
            print(f"{settings['id']}：券商無報價，略過 " + "、".join(
                f"{row['start']}→{row['end']}（{row['minutes']} 分"
                + ("，備援來源停更，僅憑主來源確認" if row["basis"] == "source_empty_primary_only" else "") + "）"
                for row in new_skips), file=sys.stderr, flush=True)
            status["broker_empty"] = _skip_summary([*self.skips, *new_skips],
                                                   (status.get("broker_empty") or {}).get("late", []))
        admitted = pd.concat([market.loc[market["time"] < cursor], eligible], ignore_index=True) if initial else eligible
        combined = admitted if initial else pd.concat([self.market, admitted], ignore_index=True)
        offsets = {kind: len(rows) for kind, rows in self.ledgers.items()}
        remote_used = False
        if self.host is None:
            self._candidate_advance(self.execution, combined)
            ledgers = self.execution.ledgers()
            execution_state = self.execution.snapshot()
            cot_evidence = _cot_evidence(self.execution, settings.get("cot_binding"), settings)
            executor = self.executor_label
        else:
            def remote_rows(frame):
                def strict(value):
                    if isinstance(value, float) and not math.isfinite(value):
                        return None
                    if isinstance(value, dict):
                        return {key: strict(item) for key, item in value.items()}
                    if isinstance(value, list):
                        return [strict(item) for item in value]
                    return value
                return [strict(json.loads(encode(row))) for row in frame.to_dict("records")]
            deltas = None
            if time.monotonic() >= self.remote_retry_at:
                try:
                    if self.remote is None:
                        self.remote = RemoteWorker(self.host)
                        existing = remote_rows(self.market) if not self.market.empty else []
                        response = self.remote.initialize(settings,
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
                        if settings.get("cot_binding") is not None:
                            from ..data.cot_context import validate_cot_evidence
                            evidence = response.get("cot_evidence")
                            if self.status.get("execution", {}).get("n_decisions", 0):
                                if (not validate_cot_evidence(evidence, settings["cot_binding"], require_live=True,
                                        expected_live_manifest_sha256=settings.get("cot_live_manifest_sha256"),
                                        expected_extension_manifest_sha256=settings.get("cot_extension_manifest_sha256"),
                                        expected_composite_manifest_sha256=settings.get("cot_composite_manifest_sha256"))
                                        or encode(evidence) != encode(self.status.get("cot_evidence"))):
                                    raise RemoteError("worker_cot_replay_mismatch")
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
                    cot_evidence = result.get("cot_evidence")
                    if settings.get("cot_binding") is not None:
                        from ..data.cot_context import validate_cot_evidence
                        if execution_state.get("n_decisions", 0) and not validate_cot_evidence(
                                cot_evidence, settings["cot_binding"], require_live=True,
                                expected_live_manifest_sha256=settings.get("cot_live_manifest_sha256"),
                                expected_extension_manifest_sha256=settings.get("cot_extension_manifest_sha256"),
                                expected_composite_manifest_sha256=settings.get("cot_composite_manifest_sha256")):
                            raise RemoteError("invalid_worker_cot_evidence")
                    executor = self.host.id
                    remote_used = True
                    self.remote_failure = None
                except Exception as exc:
                    audit_error = _remote_audit_error(exc)
                    if audit_error is not None:
                        self._latch_audit_error(audit_error)
                        raise audit_error from exc
                    initializing = self.remote is not None and not self.remote.ready
                    if self.remote is not None:
                        self.remote.close()
                        self.remote = None
                    # A failed (re)initialisation can block the loop for up to init_timeout: back off longer.
                    self.remote_retry_at = time.monotonic() + (600 if initializing else 60)
                    reason = f"{type(exc).__name__}: {exc}"
                    if reason != getattr(self, "remote_failure", None):
                        self.remote_failure = reason
                        print(f"{settings['id']}：{self.host.id} 執行失敗，本輪改在 Mac 執行（{reason}）",
                              file=sys.stderr, flush=True)
                    # Rebuild from the last committed journal before processing locally.
                    if self.execution is None:
                        self.execution = _new_execution(self.journal, settings)
                        if not self.market.empty:
                            _replay_execution(self.execution, self.market,
                                              incremental=self.incremental_config["incremental_bars"])
                            if (encode(self.execution.snapshot()) != encode(self.status.get("execution"))
                                    or any(encode(rows) != encode(self.ledgers[kind])
                                           for kind, rows in self.execution.ledgers().items())):
                                raise ValueError("重放後的持倉或賬本與已提交紀錄不符")
                            _check_cot_replay(self.execution, settings, self.status)
                    self._candidate_advance(self.execution, combined)
                    ledgers = self.execution.ledgers()
                    execution_state = self.execution.snapshot()
                    cot_evidence = _cot_evidence(self.execution, settings.get("cot_binding"), settings)
                    executor = "mac"
            else:
                if self.execution is None:
                    self.execution = _new_execution(self.journal, settings)
                    if not self.market.empty:
                        _replay_execution(self.execution, self.market,
                                          incremental=self.incremental_config["incremental_bars"])
                        if (encode(self.execution.snapshot()) != encode(self.status.get("execution"))
                                or any(encode(rows) != encode(self.ledgers[kind])
                                       for kind, rows in self.execution.ledgers().items())):
                            raise ValueError("重放後的持倉或賬本與已提交紀錄不符")
                        _check_cot_replay(self.execution, settings, self.status)
                self._candidate_advance(self.execution, combined)
                ledgers = self.execution.ledgers()
                execution_state = self.execution.snapshot()
                cot_evidence = _cot_evidence(self.execution, settings.get("cot_binding"), settings)
                executor = "mac"
        new_misses = [row for row in ledgers["rejects"][offsets["rejects"]:] if is_outage_miss(row)]
        if new_misses:
            status["network_outage_misses"] = _outage_summary(self.status.get("network_outage_misses"), new_misses)
            print(f"{settings['id']}：斷網錯過 " + "、".join(
                f"{pd.Timestamp(row['signal_time']).isoformat()} {row['direction']}" for row in new_misses),
                file=sys.stderr, flush=True)
        status.update(as_of=combined["time"].iloc[-1] + M1_STEP,
                      execution=execution_state,
                      m1_bars=self.status.get("m1_bars", 0) + len(eligible),
                      warmup_bars=len(combined) - self.status.get("m1_bars", 0) - len(eligible),
                      backfilled=self.status.get("backfilled", 0) + int(eligible["backfill"].sum()),
                      last_bar_source=str(eligible["source"].iloc[-1]),
                      last_bar_backfill=bool(eligible["backfill"].iloc[-1]),
                      last_bar_time=eligible["time"].iloc[-1].isoformat(),
                      sources_admitted={str(key): int(value) for key, value in
                                        eligible["source"].value_counts().items()},
                      executor=executor)
        if self.incremental_config["incremental_bars"]:
            status["incremental_bars_audit_rounds"] = (
                self.incremental_config["incremental_bars_audit_rounds"] + 1)
        feed_switches = []
        if active_failover:
            prior_source = str(self.market["source"].iloc[-1]) if not self.market.empty else None
            for row in admitted.itertuples(index=False):
                destination = str(row.source)
                if (prior_source is not None and destination != prior_source
                        and destination in {route["primary"], route["backup"]}):
                    reason = ("primary_unavailable" if destination == route["backup"]
                              else "primary_recovered")
                    feed_switches.append({"time": pd.Timestamp(row.time).isoformat(),
                                          "recorded_at": recorded, "pipeline": settings["id"],
                                          "symbol": settings["symbol"], "from": prior_source,
                                          "to": destination, "reason": reason})
                prior_source = destination
        if feed_switches:
            last = feed_switches[-1]
            status["last_feed_switch"] = {key: last[key] for key in ("time", "from", "to", "reason")}
        if settings.get("cot_binding") is not None:
            status["cot_evidence"] = cot_evidence
            status["cot_live_manifest_sha256"] = settings["cot_live_manifest_sha256"]
            status["cot_extension_manifest_sha256"] = settings.get("cot_extension_manifest_sha256")
            status["cot_composite_manifest_sha256"] = settings["cot_composite_manifest_sha256"]
            segments = list(self.status.get("cot_segments") or [])
            segment = {"feed_id": settings["cot_binding"]["cot_live_feed_id"],
                       "live_manifest_sha256": settings["cot_live_manifest_sha256"],
                       "extension_manifest_sha256": settings.get("cot_extension_manifest_sha256"),
                       "composite_manifest_sha256": settings["cot_composite_manifest_sha256"],
                       "start": str(self.status.get("as_of") or settings["start"]),
                       "end_exclusive": str(status["as_of"]),
                       "evidence_sha256": cot_evidence.get("evidence_sha256") if cot_evidence else None,
                       "decision_chain_sha256": cot_evidence.get("decision_chain_sha256") if cot_evidence else None}
            if (segments and segments[-1].get("live_manifest_sha256") == segment["live_manifest_sha256"]
                    and segments[-1].get("extension_manifest_sha256") == segment["extension_manifest_sha256"]
                    and segments[-1].get("composite_manifest_sha256") == segment["composite_manifest_sha256"]):
                segment["start"] = segments[-1]["start"]
                segments[-1] = segment
            else:
                segments.append(segment)
            status["cot_segments"] = segments
        try:
            self._stage_switches(feed_switches)
            self.journal.commit(admitted, status, ledgers, offsets, skips=new_skips)
        except Exception:
            if self.remote is not None:
                self.remote.close()
                self.remote = None
            self.execution = None
            raise
        self.ledgers = ledgers
        self.skips = [*self.skips, *new_skips]
        self.market, self.status = combined, status
        if self.incremental_config["incremental_bars"]:
            # The durable journal status is the source of truth for the next executor seed.
            self.incremental_config["incremental_bars_audit_rounds"] = self.status[
                "incremental_bars_audit_rounds"]
            self.run_settings = _with_runtime_options(self.run_settings, self.incremental_config)
        if feed_switches:
            self._append_switches(feed_switches)
            self.switch_stage.unlink()
        if remote_used:
            self.execution = None
        self._record_targets()

    def _late_bars(self, now, known):
        """Minutes inside recorded broker-empty skips that the live store now has anyway.

        Adopted bars are never rewritten (same contract as any bar for an already-passed minute):
        the anomaly is only listed in the status and logged. Returns None when nothing changed.
        """
        recent = [row for row in self.skips if pd.Timestamp(row["end"]) > now - LATE_CHECK_WINDOW]
        if not recent:
            return None
        try:
            bars = self.live.read(self.config["source"], self.config["symbol"],
                                  start=pd.Timestamp(min(row["start"] for row in recent)),
                                  end=pd.Timestamp(max(row["end"] for row in recent)))
        except (OSError, ValueError):
            return None
        found = set(known)
        times = bars["time"]
        for row in recent:
            inside = times[(times >= pd.Timestamp(row["start"])) & (times < pd.Timestamp(row["end"]))]
            found.update(t.isoformat() for t in inside)
        new = found - set(known)
        if not new:
            return None
        print(f"{self.config['id']}：已略過的無報價分鐘後來收到 K 線（不改寫已採用序列）：" + "、".join(sorted(new)),
              file=sys.stderr, flush=True)
        return sorted(found)

    def close(self):
        if self.remote is not None:
            self.remote.close()
            self.remote = None


def _ledger_hashes(ledgers):
    return {kind: hashlib.sha256(encode(rows).encode("utf-8")).hexdigest()
            for kind, rows in ledgers.items()}


def _audit_skips(market, skips, config, closures=()):
    """Check recorded broker-empty skips against the adopted bars only (no receiver state).

    Returns (number of inconsistent skip records, in-session minutes missing after the start that
    no skip record explains). The second figure is informational: closures may have been removed
    from settings since, and ledgers written before skip records existed carry none.
    """
    times = market["time"]
    bad = 0
    for row in skips:
        a, b = pd.Timestamp(row["start"]), pd.Timestamp(row["end"])
        ca, cb = (pd.Timestamp(x) for x in row["confirmed"])
        if not (ca <= a < b <= cb) or ((times >= a) & (times < b)).any():
            bad += 1
    start = pd.Timestamp(config["start"])
    adopted = times[times >= start]
    if adopted.empty:
        return bad, 0
    minutes = pd.date_range(start, adopted.iloc[-1], freq="min")
    missing = minutes[_expected(minutes, config["spec"]["session"], closures) & ~minutes.isin(adopted)]
    explained = np.zeros(len(missing), dtype=bool)
    for row in skips:
        explained |= (missing >= pd.Timestamp(row["start"])) & (missing < pd.Timestamp(row["end"]))
    return bad, int((~explained).sum())


def reconcile(journal: Journal, closures=()):
    saved = journal.read_snapshot(limit=-1, replay=True)
    market = saved["market"]
    if market.empty:
        return {"passed": None, "message": "尚無影子行情可重放"}
    execution = _new_execution(journal, saved["config"])
    execution.advance(market)
    checks = {kind: encode(items) == encode(saved[kind]) for kind, items in execution.ledgers().items()}
    checks["state"] = encode(execution.snapshot()) == encode(saved["status"]["execution"])
    bad, holes = _audit_skips(market, saved["skips"], saved["config"], closures)
    checks["skips"] = bad == 0
    return {"passed": all(checks.values()), "checks": checks, "n_trades": len(saved["trades"]),
            "as_of": saved["status"]["as_of"],
            "broker_empty": {"ranges": len(saved["skips"]),
                             "minutes": sum(int(row["minutes"]) for row in saved["skips"])},
            "unrecorded_holes": holes}
