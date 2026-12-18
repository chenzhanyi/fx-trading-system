"""逐分鐘決策：每個來源的 as-of 磁帶 + 純函數決策。

決策只依賴「原始行 + recv_time + source_empty 區間 + 政策」，在固定格點 τ = t+60s+k·grid 上求值，
只看 recv_time ≤ τ 的行 ⟹ 即時推進與事後補建得到逐行相同的結果。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from ..data.quality import open_mask

NS = 1_000_000_000
MIN_NS = 60 * NS
NEVER = np.iinfo(np.int64).max
BID = ("bid_open", "bid_high", "bid_low", "bid_close")
ASK = ("ask_open", "ask_high", "ask_low", "ask_close")

FULL, BID_ONLY, INVALID, REJECTED = "full", "bid_only", "invalid", "rejected"
EMPTY, PASSED, PENDING, DEAD = "empty", "passed", "pending", "dead"


def iso(ns: int | None) -> str | None:
    if ns is None or ns == NEVER:
        return None
    return pd.Timestamp(int(ns), unit="ns", tz="UTC").isoformat()


def _ns(series) -> np.ndarray:
    values = pd.to_datetime(series, utc=True, errors="coerce")
    if isinstance(values, pd.Series):
        values = values.dt.as_unit("ns")
        out = values.astype("int64").to_numpy(copy=True)
        out[values.isna().to_numpy()] = NEVER
        return out
    return np.asarray([], dtype=np.int64)


def _finite(frame: pd.DataFrame, cols) -> np.ndarray:
    if not set(cols) <= set(frame.columns):
        return np.zeros(len(frame), dtype=bool)
    return np.isfinite(frame.loc[:, list(cols)].apply(pd.to_numeric, errors="coerce")
                       .to_numpy(dtype=float, na_value=np.nan)).all(axis=1)


def subtract_ranges(ranges, covered):
    """ranges − covered（都是 [a, b) 整數區間）。"""
    out = []
    covered = merge_ranges_ns(covered)
    for a, b in merge_ranges_ns(ranges):
        cursor = a
        for c, d in covered:
            if d <= cursor or c >= b:
                continue
            if c > cursor:
                out.append((cursor, c))
            cursor = max(cursor, d)
            if cursor >= b:
                break
        if cursor < b:
            out.append((cursor, b))
    return out


def merge_ranges_ns(ranges):
    out = []
    for a, b in sorted(ranges or ()):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


class SourceTape:
    """一個來源一個品種的原始 M1 行（唯讀），提供 as-of 查詢。"""

    def __init__(self, source: str, frame: pd.DataFrame, empties=None, *, alive_lookback_ns: int,
                 limits: dict | None = None, activity=None):
        """limits：{"pip_size", "max_spread_pips", "digits"(可為 None)} ⟹ 單根自檢；
        activity：此來源（任何品種的分鐘線 recv_time + 接收端心跳首見時刻）排序後的 ns 陣列，用於分辨本機斷網。"""
        self.source = source
        self.lookback = int(alive_lookback_ns)
        frame = frame if frame is not None else pd.DataFrame(columns=["time", "recv_time"])
        if len(frame):
            times = pd.to_datetime(frame["time"], utc=True).dt.as_unit("ns")
            aligned = (times.astype("int64") % MIN_NS == 0).to_numpy()
            frame = frame.loc[aligned].assign(time=times[aligned])
            frame = frame.sort_values("time", kind="stable").drop_duplicates("time", keep="last")
        self.frame = frame.reset_index(drop=True)
        self.t = (self.frame["time"].astype("int64").to_numpy() if len(self.frame)
                  else np.asarray([], dtype=np.int64))
        self.r = _ns(self.frame["recv_time"]) if len(self.frame) else np.asarray([], dtype=np.int64)
        bid_ok = _finite(self.frame, BID)
        ask_ok = _finite(self.frame, ASK)
        self.kind = np.where(bid_ok & ask_ok, 2, np.where(bid_ok, 1, 0))
        self.reject = self._sanity(limits or {})
        own = self.r[self.r < NEVER]
        extra = np.asarray(activity if activity is not None else [], dtype=np.int64)
        self.activity = np.unique(np.concatenate([own, extra])) if len(own) or len(extra) else own
        n = len(self.t)
        self.suffix_min_r = (np.minimum.accumulate(self.r[::-1])[::-1] if n
                             else np.asarray([], dtype=np.int64))
        self.r_order = np.argsort(self.r, kind="stable")
        self.r_sorted = self.r[self.r_order]
        # empties：[(a_ns, b_ns, seen_ns 或 None)]，互不重疊（主 K 線的首見日誌切出的片段）。
        # seen 為 None ⟹ 日誌建立前就存在的確認，用代理：分鐘收盤後該來源第一次送來任何行的 recv_time。
        self.empties = sorted((int(a), int(b), None if seen is None else int(seen))
                              for a, b, seen in (empties or ()))
        self._empty_starts = np.asarray([a for a, _, _ in self.empties], dtype=np.int64)

    def _sanity(self, limits) -> np.ndarray:
        """單根自檢 ⟹ 每行的拒用原因（"" 表示通過）：OHLC 自洽、ask ≥ bid、點差上限、報價精度。"""
        n = len(self.t)
        out = np.full(n, "", dtype=object)
        if not n:
            return out
        f = self.frame
        num = lambda c: pd.to_numeric(f[c], errors="coerce").to_numpy(dtype=float) if c in f else np.full(n, np.nan)
        eps = 1e-9
        bo, bh, bl, bc = (num(c) for c in BID)
        ao, ah, al, ac = (num(c) for c in ASK)
        bad_bid = (bh + eps < np.fmax(bo, bc)) | (bl - eps > np.fmin(bo, bc)) | (bl > bh)
        has_ask = self.kind == 2
        bad_ask = has_ask & ((ah + eps < np.fmax(ao, ac)) | (al - eps > np.fmin(ao, ac)) | (ac + eps < bc)
                             | (ao + eps < bo))
        out[bad_bid & (self.kind > 0)] = "ohlc_inconsistent"
        out[bad_ask & (out == "")] = "ask_below_bid_or_inconsistent"
        pip = limits.get("pip_size")
        max_pips = limits.get("max_spread_pips")
        if pip and max_pips:
            spread_pips = (ac - bc) / float(pip)
            out[has_ask & (spread_pips > float(max_pips)) & (out == "")] = "spread_too_wide"
        digits = limits.get("digits")
        if digits is not None and "digits" in f:
            got = pd.to_numeric(f["digits"], errors="coerce").to_numpy(dtype=float)
            if isinstance(digits, (list, tuple, set, frozenset)):
                mismatch = ~np.isin(got, [float(d) for d in digits])
            else:
                mismatch = got != float(digits)
            out[(self.kind > 0) & np.isfinite(got) & mismatch & (out == "")] = "precision_mismatch"
        return out

    def active_between(self, a: int, b: int) -> bool:
        """(a, b] 內這個來源有沒有任何動靜。"""
        i = int(np.searchsorted(self.activity, b, side="right"))
        return i > 0 and self.activity[i - 1] > a

    def heard(self, tau: int, stale_ns: int) -> bool:
        """(τ − stale, τ] 內這個來源有沒有任何動靜（任何品種的分鐘線或接收端心跳）。"""
        i = int(np.searchsorted(self.activity, tau, side="right"))
        return i > 0 and self.activity[i - 1] > tau - stale_ns

    # ── as-of 查詢 ──
    def bar_index(self, t: int):
        i = int(np.searchsorted(self.t, t))
        return i if i < len(self.t) and self.t[i] == t else None

    def empty_range(self, t: int):
        """覆蓋 [t, t+60s) 的確認無報價片段 ⟹ (起, 止, 可見時刻)；沒有完整覆蓋 ⟹ None。"""
        if not len(self.empties):
            return None
        k = int(np.searchsorted(self._empty_starts, t + MIN_NS, side="left"))
        pieces = []
        while k > 0 and self.empties[k - 1][1] > t:   # 片段互不重疊且按起點排序 ⟹ 覆蓋者連在一起
            pieces.append(self.empties[k - 1])
            k -= 1
        pieces.reverse()
        cursor, known = t, 0
        for a, b, seen in pieces:
            if a > cursor:
                return None
            cursor = max(cursor, b)
            if seen is None:
                # 接收端的確認是「EA 把這段有的根都發了」⟹ 確認與該段的根同包到達。磁帶裡（無論何時收到）
                # 有這一根 ⟹ 它不是無報價分鐘，只是那時還沒收到；代理不適用。
                if self.bar_index(t) is not None:
                    return None
                proxy = self.next_recv(t, t + MIN_NS - 1)
                seen = NEVER if proxy is None else proxy
            known = max(known, seen)
            if cursor >= t + MIN_NS:
                return pieces[0][0], cursor, known
        return None

    def last_recv(self, t: int, tau: int):
        i0 = int(np.searchsorted(self.t, t - self.lookback))
        i1 = int(np.searchsorted(self.t, tau, side="right"))
        if i1 <= i0:
            return None
        window = self.r[i0:i1]
        window = window[window <= tau]
        return int(window.max()) if len(window) else None

    def next_recv(self, t: int, tau: int):
        """τ 之後第一個 recv_time（只算分鐘 t 視角下會用到的行：time ≥ t − lookback）。"""
        j = int(np.searchsorted(self.r_sorted, tau, side="right"))
        floor_t = t - self.lookback
        while j < len(self.r_sorted):
            if self.r_sorted[j] == NEVER:
                return None
            if self.t[self.r_order[j]] >= floor_t:
                return int(self.r_sorted[j])
            j += 1
        return None

    def state(self, t: int, tau: int, stale_ns: int) -> dict:
        i = self.bar_index(t)
        if i is not None and self.r[i] <= tau:
            kind = {2: FULL, 1: BID_ONLY, 0: INVALID}[int(self.kind[i])]
            if kind != INVALID and self.reject[i]:
                return {"state": REJECTED, "index": i, "recv": int(self.r[i]), "reject": str(self.reject[i])}
            return {"state": kind, "index": i, "recv": int(self.r[i])}
        out = {}
        empty = self.empty_range(t)
        if empty is not None:
            out["empty"] = empty
            if empty[2] <= tau:
                return {"state": EMPTY, "empty": empty}
        last = self.last_recv(t, tau)
        out["last_recv"] = last
        if last is None or last <= tau - stale_ns:
            return {"state": DEAD, **out}
        j = int(np.searchsorted(self.t, t, side="right"))
        if j < len(self.t) and self.suffix_min_r[j] <= tau:
            return {"state": PASSED, **out}
        return {"state": PENDING, **out}


@dataclass
class Decision:
    t: int
    tau: int
    kind: str                     # bar / empty / closed / wait
    basis: str = ""
    source_rank: int | None = None
    index: int | None = None
    reason: str = ""
    evidence: dict = field(default_factory=dict)
    flags: list = field(default_factory=list)


def _evidence(t, tau, tapes, states, grace_end):
    out = {"tau": iso(tau), "grace_end": iso(grace_end), "sources": {}}
    for tape, st in zip(tapes, states):
        row = {"state": st["state"]}
        if "recv" in st:
            row["recv"] = iso(st["recv"])
        if "reject" in st:
            row["reject"] = st["reject"]
        if "last_recv" in st:
            row["last_recv"] = iso(st["last_recv"])
        if "empty" in st:
            a, b, known = st["empty"]
            row["empty"] = [iso(a), iso(b), iso(known)]
        out["sources"][tape.source] = row
    return out


def health(t: int, tapes, policy: dict, symbol: str, pip_size: float) -> dict:
    """分鐘 t 視角下各來源近期是否長期偏離（只看 t 之前 health_window 分鐘、recv ≤ t+60s 的行；決定論）。

    每分鐘看每個來源的 bid_close 與其他來源是否一致（差 ≤ max_dev_pips）；至少要有兩個其他來源才判，
    與不到半數的其他來源一致 ⟹ 該分鐘偏離（兩個來源互相不一致時分不出誰錯 ⟹ 不判）。
    偏離比例超過 degrade_ratio ⟹ degraded。
    """
    # 一或兩個來源時，沒有任何來源能取得兩個同儕的歷史報價。當根的雙來源核對仍由 decide 執行。
    if len(tapes) in (1, 2):
        return {}
    xc = policy["cross_check"]
    window = int(xc["health_window_minutes"]) * MIN_NS
    tau_h = t + MIN_NS
    minutes = np.arange(t - window, t, MIN_NS, dtype=np.int64)
    if not len(minutes):
        return {}
    cols = []
    for tape in tapes:
        col = np.full(len(minutes), np.nan)
        i0, i1 = int(np.searchsorted(tape.t, t - window)), int(np.searchsorted(tape.t, t))
        if i1 > i0:
            idx = np.arange(i0, i1)
            ok = (tape.r[idx] <= tau_h) & (tape.kind[idx] > 0) & (tape.reject[idx] == "")
            idx = idx[ok]
            if len(idx):
                pos = ((tape.t[idx] - (t - window)) // MIN_NS).astype(int)
                col[pos] = pd.to_numeric(tape.frame["bid_close"].iloc[idx], errors="coerce").to_numpy(dtype=float)
        cols.append(col)
    mat = np.vstack(cols)
    thr = float(xc["max_dev_pips"][symbol]) * pip_size
    out = {}
    for k, tape in enumerate(tapes):
        others = np.delete(mat, k, axis=0)
        n_others = np.isfinite(others).sum(axis=0)
        mine = mat[k]
        judge = np.isfinite(mine) & (n_others >= 2)
        if judge.any():
            sub = others[:, judge]
            agree = (np.isfinite(sub) & (np.abs(sub - mine[judge]) <= thr)).sum(axis=0)
            dev = agree * 2 < n_others[judge]
        else:
            dev = np.asarray([], dtype=bool)
        compared, deviant = int(judge.sum()), int(dev.sum())
        degraded = compared >= int(xc["health_min_compared"]) and deviant > float(xc["degrade_ratio"]) * compared
        if compared or degraded:
            out[tape.source] = {"compared": compared, "deviant": deviant, "degraded": bool(degraded)}
    return out


def cross_check(cands, states, tapes, thr_price):
    """同一分鐘各候選根互相核對 bid_close（差 ≤ thr_price 算一致）。

    ≥2 個其他候選：與不到半數的其他候選一致 ⟹ 少數方，當根不採用；只有 1 個其他候選且不一致 ⟹ 只標 disagree
    （分不出誰錯）。detail 記每個來源與其他候選中位數的差。"""
    values = {i: float(tapes[i].frame["bid_close"].iloc[states[i]["index"]]) for i in cands}
    deviant, disagree, detail = set(), False, {}
    for i in cands:
        others = [v for j, v in values.items() if j != i]
        if not others:
            continue
        agree = sum(1 for v in others if abs(values[i] - v) <= thr_price)
        if len(others) >= 2 and agree * 2 < len(others):
            deviant.add(i)
        elif len(others) == 1 and not agree:
            disagree = True
        if agree < len(others):
            detail[tapes[i].source] = round(values[i] - float(np.median(others)), 10)
    return deviant, disagree, detail


def decide(t: int, tau: int, tapes, policy: dict, expected: bool, *, source_health=None, symbol=None,
           pip_size=None) -> Decision:
    stale = int(policy["stale_seconds"] * NS)
    grace_end = t + MIN_NS + int(policy["grace_seconds"] * NS)
    xc = policy["cross_check"]
    check_end = t + MIN_NS + int(xc["check_wait_seconds"] * NS)
    states = [tape.state(t, tau, stale) for tape in tapes]
    kinds = [s["state"] for s in states]
    names = [tape.source for tape in tapes]
    evidence = _evidence(t, tau, tapes, states, grace_end)
    source_health = source_health or {}
    degraded = {i for i, name in enumerate(names) if source_health.get(name, {}).get("degraded")}
    if source_health:
        evidence["health"] = source_health
    pending = [i for i, k in enumerate(kinds) if k == PENDING]
    # 選根時要等的來源：還沒送到的，或剛靜默不久的（偶爾整批遲到幾分鐘）；長時間沒聲音的不等。降級來源不等。
    long_dead = int(policy["long_dead_seconds"] * NS)
    waiters = [i for i, (k, st) in enumerate(zip(kinds, states)) if i not in degraded and (
               k == PENDING or (k == DEAD and st.get("last_recv") is not None and st["last_recv"] > tau - long_dead))]
    in_grace = tau < grace_end
    flags = []

    cands = [i for i, k in enumerate(kinds) if k in (FULL, BID_ONLY)]
    if cands:
        # 核對要等其他活著的來源送到（最多 check_wait_seconds）；沒等到就照現有的比，並標 unchecked。
        others_pending = [i for i in pending if i not in degraded]
        if others_pending and tau < check_end:
            return Decision(t, tau, "wait", reason=f"等待 {names[others_pending[0]]} 送到以做跨來源核對",
                            evidence=evidence)
        if symbol is not None and pip_size:
            thr = float(xc["max_dev_pips"][symbol]) * float(pip_size)
            deviant, disagree, detail = cross_check(cands, states, tapes, thr)
        else:
            deviant, disagree, detail = set(), False, {}
        if detail:
            evidence["cross_check"] = detail
        if deviant:
            evidence["deviant"] = [names[i] for i in sorted(deviant)]
            flags.append("deviant_rejected")
        if disagree:
            flags.append("sources_disagree")
        if len(cands) == 1:
            flags.append("unchecked")
        if deviant and len(deviant) == len(cands):
            # 誰都不和誰一致：沒有多數可依。寬限內等更多來源；寬限到了照優先序取，標 sources_disagree，主 K 線不停。
            if in_grace:
                return Decision(t, tau, "wait", reason="候選根互不一致，等待更多來源", evidence=evidence)
            deviant = set()
            flags = [f for f in flags if f != "deviant_rejected"] + ["sources_disagree"]
        healthy = [i for i in cands if i not in deviant and i not in degraded]
        usable = healthy or [i for i in cands if i not in deviant]   # 只剩降級來源 ⟹ 照用並標記，不讓主 K 線停
        if not healthy and usable:
            flags.append("degraded_source")
    else:
        usable = []

    full = [i for i in usable if kinds[i] == FULL]
    if full:
        best = full[0]
        higher_pending = [i for i in waiters if i < best]
        if higher_pending and in_grace:
            return Decision(t, tau, "wait", reason=f"等待較優先來源 {names[higher_pending[0]]}", evidence=evidence)
        basis = ("top_priority" if best == 0 else
                 "fallback_after_grace" if higher_pending else "fallback_higher_settled")
        return Decision(t, tau, "bar", basis, best, states[best]["index"], evidence=evidence, flags=flags)

    bid_only = [i for i in usable if kinds[i] == BID_ONLY]
    if bid_only:
        if waiters and in_grace:
            return Decision(t, tau, "wait", reason=f"只有缺 ask 的根，等待 {names[waiters[0]]} 的整根",
                            evidence=evidence)
        best = bid_only[0]
        return Decision(t, tau, "bar", "estimated_ask", best, states[best]["index"], evidence=evidence, flags=flags)

    if cands:   # 防禦：有價就不能當成無報價（上面已保證全被否決時寬限後仍取根，這裡理論上到不了）
        return Decision(t, tau, "wait", reason="所有候選根都被跨來源核對否決，等待更多來源", evidence=evidence)

    if not expected:
        if pending and in_grace:
            return Decision(t, tau, "wait", reason=f"時段外，等待 {names[pending[0]]}", evidence=evidence)
        return Decision(t, tau, "closed", "closed_no_quote", evidence=evidence)

    confirmers = [i for i, k in enumerate(kinds) if k == EMPTY]
    objectors = [i for i, k in enumerate(kinds) if k in (PENDING, PASSED, INVALID, REJECTED)]
    abstain = [i for i, k in enumerate(kinds) if k == DEAD]
    evidence["abstain"] = [names[i] for i in abstain]
    if confirmers and not objectors and abstain:
        # 有人棄權：確認可見後再等一個寬限，給剛恢復的來源（例如斷線後兩邊先後重新同步）送來數據的機會。
        settle = max(states[i]["empty"][2] for i in confirmers) + int(policy["grace_seconds"] * NS)
        if tau < settle:
            return Decision(t, tau, "wait", reason=f"已有確認無報價，等待棄權來源 {names[abstain[0]]} 寬限",
                            evidence=evidence)
    if confirmers and not objectors:
        return Decision(t, tau, "empty", "empty_live_confirmed" if abstain else "empty_all_confirmed",
                        evidence=evidence)
    if objectors:
        reason = "、".join(f"{names[i]}（{kinds[i]}）" for i in objectors)
        reason = f"缺這一分鐘，等待確認無報價：{reason}"
    elif not any(tape.heard(tau, stale) for tape in tapes):
        reason = "本機網路中斷（所有來源同時停止：沒有分鐘線也沒有心跳）；恢復後由 EA 歷史回補"
    else:
        alive = [tape.source for tape in tapes if tape.heard(tau, stale)]
        reason = f"來源在線但沒有這個品種的分鐘線（{'、'.join(alive)}），無人能確認無報價"
    return Decision(t, tau, "wait", reason=reason, evidence=evidence)


def next_event(t: int, tau: int, tapes, policy: dict):
    """τ 之後決策可能改變的最早時刻（新行到、某來源轉死、寬限到、無報價區間變可見）。"""
    stale = int(policy["stale_seconds"] * NS)
    grace_end = t + MIN_NS + int(policy["grace_seconds"] * NS)
    check_end = t + MIN_NS + int(policy["cross_check"]["check_wait_seconds"] * NS)
    events = [when for when in (grace_end, check_end) if when > tau]
    for tape in tapes:
        nxt = tape.next_recv(t, tau)
        if nxt is not None:
            events.append(nxt)
        last = tape.last_recv(t, tau)
        if last is not None and last + stale > tau:
            events.append(last + stale)
        empty = tape.empty_range(t)
        if empty is not None and empty[2] < NEVER:
            for when in (empty[2], empty[2] + int(policy["grace_seconds"] * NS)):
                if when > tau:
                    events.append(when)
    return min(events) if events else None


def ceil_grid(x: int, grid_ns: int) -> int:
    return -(-int(x) // grid_ns) * grid_ns


def run_decisions(tapes, policy: dict, session: dict, start_t: int, prev_decided: int, until_tau: int, *,
                  symbol=None, pip_size=None):
    """從 start_t 起按順序決策，直到第一個在 until_tau 前仍需等待的分鐘。

    回傳 (decisions, waiting)；waiting 是 Decision(kind='wait') 或 None。
    """
    grid = int(policy["grid_seconds"] * NS)
    decisions, waiting = [], None
    last_minute = (until_tau - MIN_NS) // MIN_NS * MIN_NS
    if last_minute < start_t:
        return decisions, None
    minutes = pd.date_range(pd.Timestamp(start_t, unit="ns", tz="UTC"),
                            pd.Timestamp(last_minute, unit="ns", tz="UTC"), freq="min")
    expected = open_mask(minutes, session)
    t = start_t
    for k in range(len(minutes)):
        tau = ceil_grid(max(t + MIN_NS, prev_decided), grid)
        decision = None
        source_health = health(t, tapes, policy, symbol, pip_size) if symbol is not None and pip_size else {}
        while tau <= until_tau:
            d = decide(t, tau, tapes, policy, bool(expected[k]), source_health=source_health, symbol=symbol,
                       pip_size=pip_size)
            if d.kind != "wait":
                decision = d
                break
            waiting = d
            nxt = next_event(t, tau, tapes, policy)
            if nxt is None:
                # 沒有可預見的事件了：用最新格點重算一次，只為讓等待原因反映現況（例如心跳仍在 ⟹ 不是斷網）。
                last = until_tau // grid * grid
                if last > tau:
                    d = decide(t, last, tapes, policy, bool(expected[k]), source_health=source_health,
                               symbol=symbol, pip_size=pip_size)
                    if d.kind == "wait":
                        waiting = d
                break
            tau = ceil_grid(max(nxt, tau + 1), grid)
        if decision is None:
            if waiting is None or waiting.t != t:
                waiting = Decision(t, tau, "wait", reason="分鐘尚未到決策時刻")
            return decisions, waiting
        grace_end = t + MIN_NS + int(policy["grace_seconds"] * NS)
        stale = int(policy["stale_seconds"] * NS)
        if (expected[k] and decision.tau > grace_end
                and not any(tape.active_between(t + MIN_NS, grace_end) for tape in tapes)):
            # 交易時段內，收盤到寬限結束之間所有來源（任何品種、含心跳）都沒有任何動靜 ⟹ 本機網路中斷；
            # 這一根是恢復後才補到的。時段外（週末、日休）沒有動靜是常態，不標。
            decision.flags.append("network_outage")
            decision.evidence["network_outage"] = True
        decisions.append(decision)
        waiting = None
        prev_decided = decision.tau
        t += MIN_NS
    return decisions, None


def evidence_json(evidence: dict) -> str:
    return json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
