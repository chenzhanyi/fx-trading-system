"""主 K 線建造器：單一寫者（每品種一把檔案鎖），從各來源原始 M1 與接收端 source_empty 推進。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd

from .._atomic import exclusive_file_lock, replacement_path
from ..bridge.livestore import LIVE_COLS
from .core import MIN_NS, NS, NEVER, SourceTape, _ns, evidence_json, iso, run_decisions, subtract_ranges
from .estimate import estimate_asks
from .policy import policy_sha256
from .store import GENESIS, MASTER_COLS, MasterStore, chain_next, normalize

COPY_COLS = [c for c in LIVE_COLS if c not in ("offset_from", "time_server")]
SAFETY_NS = 3 * NS   # 只決策到 now − 3 秒：避免讀到接收端寫到一半（recv_time 已定、行尚未落盤）
HEARTBEAT_KEEP_NS = 8 * 86400 * NS   # 心跳首見日誌保留 8 天（≥ EA 歷史回補 7 天 + 1）


def receiver_heartbeats(state_file):
    """接收端狀態檔裡各來源最近一次心跳／任何封包時刻 ⟹ {來源: [UTC Timestamp]}；讀不到 ⟹ {}。"""
    def read():
        try:
            data = json.loads(Path(state_file).read_text(encoding="utf-8"))
            out = {}
            for source, info in (data.get("sources") or {}).items():
                stamps = []
                for key in ("last_heartbeat", "last_seen"):
                    try:
                        stamps.append(_utc(info[key]))
                    except (KeyError, TypeError, ValueError):
                        pass
                out[source] = stamps
            return out
        except (OSError, ValueError, AttributeError):
            return {}
    return read


def _utc(value):
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


class MasterBuilder:
    def __init__(self, live, store: MasterStore, symbols: dict, policy: dict, empty_ranges=None, clock=None,
                 heartbeats=None):
        """empty_ranges(source, symbol) → [(a, b)] UTC 秒或 None；clock() → 現在（UTC Timestamp）；
        heartbeats() → {來源: [時刻]}（接收端最近心跳；用來分辨「本機斷網」與「來源在線但沒送分鐘線」）。"""
        self.live = live
        self.store = store
        self.symbols = symbols
        self.policy = policy
        self.policy_sha = policy_sha256(policy)
        self.empty_ranges = empty_ranges or (lambda source, symbol: None)
        self.clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        self.heartbeats = heartbeats or (lambda: {})
        self._last_advance: dict[str, float] = {}

    def policy_sha_for(self, symbol: str) -> str:
        return policy_sha256(self.policy, symbol=symbol)

    def with_policy(self, policy):
        if policy is self.policy:
            return self
        from ..bridge.collection import merged_symbols

        symbols = self.symbols
        if set(policy["symbols"]) - set(symbols):
            symbols = merged_symbols(symbols)
        return MasterBuilder(self.live, self.store, symbols, policy, empty_ranges=self.empty_ranges,
                             clock=self.clock, heartbeats=self.heartbeats)

    # ── 狀態檔 ──
    def _state_path(self, symbol):
        return self.store.sym_dir(symbol) / "status.json"

    def read_status(self, symbol) -> dict:
        try:
            return json.loads(self._state_path(symbol).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _write_status(self, symbol, status):
        path = self._state_path(symbol)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".status.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, path)

    # ── 推進 ──
    def _seen_path(self, symbol):
        return self.store.sym_dir(symbol) / "empty_seen.json"

    def observe_empties(self, symbol, now, cutoff) -> dict:
        """接收端 source_empty 的「首見時刻」日誌（只保留覆蓋 cutoff 之後的片段）。

        接收端把確認區間合併成大段、也不記寫入時間；主 K 線自己記：本輪第一次看到的部分 ⟹ seen=now。
        日誌第一次建立時已存在的部分 seen=None（決策時改用代理）。發布的每一行 evidence 都帶著所用片段，
        所以日誌只需保留未發布分鐘用得到的部分。
        """
        path = self._seen_path(symbol)
        try:
            log = json.loads(path.read_text(encoding="utf-8"))
            first = False
        except (OSError, ValueError):
            log, first = {}, True
        changed = first
        for source in self.policy["priority"]:
            pieces = [tuple(p) for p in log.get(source, []) if p[1] > cutoff]
            raw = self.empty_ranges(source, symbol) or []
            current = [(max(int(a) * NS, cutoff), int(b) * NS) for a, b in raw if int(b) * NS > cutoff]
            new = subtract_ranges(current, [(a, b) for a, b, _ in pieces])
            seen = None if first else int(now.value)
            if new or len(pieces) != len(log.get(source, [])):
                changed = True
            log[source] = sorted([*pieces, *[(a, b, seen) for a, b in new]])
        if changed:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".empty_seen.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(log), encoding="utf-8")
            os.replace(tmp, path)
        return log

    def observe_heartbeats(self, now) -> dict:
        """心跳首見日誌（所有品種共用一份）：每輪把接收端狀態檔裡的最近心跳記下來，記的是「本輪看到」的時刻。

        記 min(心跳時刻, now)：之後重放只會用到 ≤ 決策時刻的記錄，與即時推進看到的一致。"""
        path = self.store.root / "heartbeat_seen.json"
        observations = self.heartbeats() or {}
        with exclusive_file_lock(path.with_name(".heartbeat.lock")):
            try:
                log = {k: [int(v) for v in vs] for k, vs in json.loads(path.read_text(encoding="utf-8")).items()}
            except (OSError, ValueError, AttributeError, TypeError):
                log = {}
            cutoff = int(now.value) - HEARTBEAT_KEEP_NS
            changed = False
            for source, stamps in observations.items():
                if source not in self.policy["priority"]:
                    continue
                kept = [v for v in log.get(source, []) if v > cutoff]
                for stamp in stamps:
                    value = min(int(_utc(stamp).value), int(now.value))
                    if value > cutoff and value not in kept:
                        kept.append(value)
                        changed = True
                changed |= len(kept) != len(log.get(source, []))
                log[source] = sorted(kept)
            if changed:
                with replacement_path(path) as tmp:
                    tmp.write_text(json.dumps(log), encoding="utf-8")
        return log

    def _read(self, source, symbol, start):
        try:
            return self.live.read(source, symbol, start=start)
        except (FileNotFoundError, ValueError):
            return pd.DataFrame(columns=COPY_COLS)

    def tapes(self, symbol, load_start, empties=None, heartbeat_log=None):
        lookback = int(self.policy["alive_lookback_minutes"] * MIN_NS)
        spec = self.symbols.get(symbol, {})
        xc = self.policy.get("cross_check") or {}
        out = []
        drop = set(self.policy.get("_dynamic_symbols") or ()) - {symbol}
        for source in self.policy["priority"]:
            frame = self._read(source, symbol, load_start)
            # 這個來源的任何動靜：其他品種的分鐘線 recv_time + 心跳日誌 ⟹ 分辨本機斷網與來源只是沒送這個品種
            activity = [np.asarray((heartbeat_log or {}).get(source, []), dtype=np.int64)]
            for other in self.policy["symbols"]:
                if other != symbol and other not in drop:
                    o = self._read(source, other, load_start)
                    if len(o):
                        r = pd.to_datetime(o["recv_time"], utc=True, errors="coerce").dropna()
                        activity.append(r.dt.as_unit("ns").astype("int64").to_numpy())
            limits = {"pip_size": spec.get("pip_size"),
                      "max_spread_pips": (xc.get("max_spread_pips") or {}).get(symbol),
                      "digits": ((self.policy.get("source_digits") or {}).get(source) or {}).get(symbol)}
            out.append(SourceTape(source, frame, (empties or {}).get(source, []), alive_lookback_ns=lookback,
                                  limits=limits, activity=np.concatenate(activity)))
        return out

    def _first_collected_minute(self, symbol, start, until):
        """新增品種的發布期間從該品種已收妥的第一個完整分鐘起算，價量品質仍由逐根決策裁定。"""
        earliest = None
        end = pd.Timestamp(until, unit="ns", tz="UTC")
        for source in self.policy["priority"]:
            raw = self.live.read(source, symbol, start=start, end=end)
            if raw.empty:
                continue
            t = _ns(raw["time"])
            received = _ns(raw["recv_time"])
            known = t[(t % MIN_NS == 0) & (t >= start.value) & (t <= until - MIN_NS) & (received <= until)]
            if len(known):
                first = int(known.min())
                earliest = first if earliest is None else min(earliest, first)
        return earliest

    def advance(self, symbol: str, now=None, *, max_catchup=None, min_interval_s: float = 0.0,
                blocking=True, replay_start=None) -> dict:
        if symbol not in self.policy["symbols"]:
            raise ValueError(f"主 K 線未設定品種 {symbol}")
        mono = time.monotonic()
        if min_interval_s and mono - self._last_advance.get(symbol, -1e18) < min_interval_s:
            return {"symbol": symbol, "skipped": "throttled"}
        self._last_advance[symbol] = mono
        with self.store.lock(symbol, blocking=blocking) as held:
            if not held:
                return {"symbol": symbol, "skipped": "locked"}
            return self._advance_locked(symbol, _utc(now if now is not None else self.clock()), max_catchup,
                                        replay_start)

    def _advance_locked(self, symbol, now, max_catchup, replay_start):
        started = time.perf_counter()
        front = self.store.frontier(symbol)
        start = _utc(self.policy["start_utc"])
        until = int(now.value) - SAFETY_NS
        status = self.read_status(symbol)
        if front is None:
            start_t, prev_decided, chain = int(start.value), 0, GENESIS
            if symbol in self.policy.get("_dynamic_symbols", ()):
                # 重放已發布的區間有固定起點。事後晚到的更早回補不能倒改原有鏈的起點。
                start_t = (self._first_collected_minute(symbol, start, until) if replay_start is None
                           else max(start_t, int(_utc(replay_start).value)))
                if start_t is None:
                    status = {"symbol": symbol, "behind": False, "checked_at": now.isoformat(),
                              "frontier": None, "decided_at": None, "published_last_pass": 0,
                              "waiting": {"minute": None, "reason": "等待首次收到此品種已收盤的 M1 行情"},
                              "policy_sha256": self.policy_sha_for(symbol)}
                    self._write_status(symbol, status)
                    return status
                status["collection_start"] = iso(start_t)
                status.pop("waiting", None)
        else:
            start_t = int(front[0].value) + MIN_NS
            prev_decided, chain = int(front[1].value), front[2]
        if max_catchup is not None and until - start_t > int(pd.Timedelta(max_catchup).value):
            status.update(symbol=symbol, behind=True, checked_at=now.isoformat(),
                          note="落後太多，讀者不補建；請跑 fx master build")
            self._write_status(symbol, status)
            return status
        lookback = int(self.policy["alive_lookback_minutes"] * MIN_NS)
        load_start = pd.Timestamp(start_t - lookback - MIN_NS, unit="ns", tz="UTC")
        empties = self.observe_empties(symbol, now, int(load_start.value))
        heartbeat_log = self.observe_heartbeats(now)
        tapes = self.tapes(symbol, load_start, empties, heartbeat_log)
        session = self.symbols[symbol]["session"]
        decisions, waiting = run_decisions(tapes, self.policy, session, start_t, prev_decided, until,
                                           symbol=symbol, pip_size=float(self.symbols[symbol]["pip_size"]))
        frame = self._rows(symbol, tapes, decisions)
        chains = []
        for row in frame.to_dict("records"):
            chain = chain_next(chain, row)
            chains.append(chain)
        frame["master_chain"] = pd.Series(chains, dtype=object)
        published = self.store.append(symbol, frame) if len(frame) else 0
        front = self.store.frontier(symbol)
        late = self._scan_late(symbol, tapes, status, front)
        status.pop("note", None)
        status.update({
            "symbol": symbol, "behind": False, "checked_at": now.isoformat(),
            "frontier": None if front is None else front[0].isoformat(),
            "decided_at": None if front is None else front[1].isoformat(),
            "published_last_pass": published,
            "waiting": None if waiting is None else {
                "minute": iso(waiting.t), "reason": waiting.reason, "evidence": waiting.evidence},
            "policy_sha256": self.policy_sha_for(symbol),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        })
        # The frontier may be a closed or confirmed-empty minute. Placement needs the
        # last actual completed price bar and the time of a recorded market outage.
        price_rows = frame[frame["kind"] == "bar"]
        if len(price_rows):
            status["last_complete_bar"] = price_rows["time"].iloc[-1].isoformat()
            gaps = price_rows[price_rows["master_flags"].str.contains("network_outage", na=False)]
            if len(gaps):
                status["last_market_outage"] = gaps["time"].iloc[-1].isoformat()
        status["late_total"] = int(status.get("late_total", 0)) + late
        self._write_status(symbol, status)
        return status

    def _rows(self, symbol, tapes, decisions):
        rows, targets = [], []
        policy_sha = self.policy_sha_for(symbol)
        for d in decisions:
            evidence = dict(d.evidence)
            row = {"time": pd.Timestamp(d.t, unit="ns", tz="UTC"), "kind": d.kind, "master_basis": d.basis,
                   "master_decided_at": pd.Timestamp(d.tau, unit="ns", tz="UTC"),
                   "master_flags": ",".join(sorted(set(d.flags))),
                   "master_policy_sha256": policy_sha}
            if d.kind == "bar":
                tape = tapes[d.source_rank]
                raw = tape.frame.iloc[d.index]
                row.update({col: raw[col] for col in COPY_COLS if col in raw.index and col != "time"})
                row["source"] = tape.source
                row["ask_provenance"] = "source"
                if d.basis == "estimated_ask":
                    targets.append((len(rows), {"t": d.t, "tau": d.tau, "source": tape.source,
                                                "row": {**raw.to_dict(), "time": row["time"]}}))
            row["_evidence"] = evidence
            rows.append(row)
        if targets:
            patches = self._estimate(symbol, [t for _, t in targets])
            for (pos, _), patch in zip(targets, patches):
                rows[pos]["_evidence"]["estimate"] = patch.pop("estimate")
                rows[pos].update(patch)
        for row in rows:
            row["master_evidence"] = evidence_json(row.pop("_evidence"))
        return normalize(pd.DataFrame(rows, columns=[c for c in MASTER_COLS if c != "master_chain"]))

    def _estimate(self, symbol, targets):
        days = self.policy["ask_estimate"]["lookback_days"]
        t_min = min(t["t"] for t in targets)
        t_max = max(t["t"] for t in targets)
        start = pd.Timestamp(t_min, unit="ns", tz="UTC") - pd.Timedelta(days=days + 1)
        end = pd.Timestamp(t_max, unit="ns", tz="UTC") + pd.Timedelta(minutes=1)
        frames = {}
        for source in self.policy["priority"]:
            try:
                frames[source] = self.live.read(source, symbol, start=start, end=end)
            except (FileNotFoundError, ValueError):
                frames[source] = None
        spec = self.symbols[symbol]
        return estimate_asks(targets, frames, symbol, spec["session"], self.policy, float(spec["pip_size"]))

    def _scan_late(self, symbol, tapes, status, front) -> int:
        """已發布分鐘之後才到（recv_time > decided_at）且與發布內容不同的原始行 ⟹ late.jsonl。

        只掃 recv_time ∈ (上次掃到, 前沿 decided_at]：更晚到的行可能屬於還沒發布的分鐘，下一輪再掃。
        只看本輪載入的窗口（前沿前 lookback 分鐘起）；更舊分鐘的晚到由 fx master verify 全量比對。
        """
        if front is None:
            return 0
        scanned = status.get("late_scanned_recv")
        scanned_ns = int(pd.Timestamp(scanned).value) if scanned else 0
        bound = int(front[1].value)
        candidates = [(tape, np.flatnonzero((tape.r > scanned_ns) & (tape.r <= bound))) for tape in tapes]
        if not any(len(idx) for _, idx in candidates):
            status["late_scanned_recv"] = iso(max(scanned_ns, bound))
            return 0
        lo = min(int(tape.t[idx].min()) for tape, idx in candidates if len(idx))
        published = self.store.read(symbol, start=pd.Timestamp(lo, unit="ns", tz="UTC"), kinds=None)
        if published.empty:
            status["late_scanned_recv"] = iso(max(scanned_ns, bound))
            return 0
        pub = published.set_index(published["time"].astype("int64"))
        lines, max_r = [], max(scanned_ns, bound)
        for tape, idx in candidates:
            for i in idx:
                t, r = int(tape.t[i]), int(tape.r[i])
                if t not in pub.index:
                    continue
                row = pub.loc[t]
                if r <= int(row["master_decided_at"].value):
                    continue
                raw = tape.frame.iloc[i]
                kind = int(tape.kind[i])
                rank = self.policy["priority"].index(tape.source)
                if row["kind"] == "bar":
                    same_prices = all(_same(raw.get(c), row[c]) for c in (
                        "bid_open", "bid_high", "bid_low", "bid_close",
                        "ask_open", "ask_high", "ask_low", "ask_close"))
                    published_rank = (self.policy["priority"].index(row["source"])
                                      if row["source"] in self.policy["priority"] else len(self.policy["priority"]))
                    if row["source"] == tape.source:
                        category = None if same_prices or row["master_basis"] == "estimated_ask" else "revised"
                        if row["master_basis"] == "estimated_ask" and kind == 2:
                            category = "real_ask_late"
                    elif kind == 2 and rank < published_rank:
                        category = "higher_priority_late"
                    elif kind == 2 and row["master_basis"] == "estimated_ask":
                        category = "real_ask_late"
                    else:
                        category = None
                elif row["kind"] == "empty":
                    category = "contradicts_empty" if kind > 0 else None
                else:
                    category = "closed_had_quote" if kind > 0 else None
                if category is None:   # 不會改變當時決策的晚到（例如較低優先來源事後補件）不記
                    continue
                lines.append({"minute": iso(t), "source": tape.source, "recv": iso(r), "category": category,
                              "published_kind": row["kind"], "published_source": row["source"],
                              "published_basis": row["master_basis"],
                              "published_decided_at": row["master_decided_at"].isoformat(),
                              "late_kind": {2: "full", 1: "bid_only", 0: "invalid"}[kind],
                              "contradicts_empty": category == "contradicts_empty"})
        if lines:
            path = self.store.sym_dir(symbol) / "late.jsonl"
            with path.open("a", encoding="utf-8") as stream:
                for line in lines:
                    stream.write(json.dumps(line, ensure_ascii=False) + "\n")
            status["late_contradicts_empty"] = int(status.get("late_contradicts_empty", 0)) + sum(
                1 for line in lines if line["contradicts_empty"])
        status["late_scanned_recv"] = iso(max_r)
        return len(lines)


def _same(a, b) -> bool:
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    return (np.isnan(a) and np.isnan(b)) or a == b
