"""Advance the shared execution engine without closing positions at each poll."""
from __future__ import annotations

import numbers

import pandas as pd

import numpy as np

from ..backtest import CostModel, Sizing
from ..backtest.engine import PX, _Engine
from ..backtest.gate import M1_STEP
from ..backtest.strategy import Open, PlaceOrder

# network_outage（主K線設計 §13、§15）：這一分鐘是本機斷網後補回的根。只有 True 才寫進帳本列
# （其他一律不寫這個鍵，見 bar_row），所以沒有斷網的列與舊帳本逐位元組相同；舊列沒有這個鍵 ⟹ 視為沒有斷網。
OUTAGE = "network_outage"
BAR_COLUMNS = ("time", *PX, "volume", "source", "backfill", "recv_time", "ask_rule",
               "ask_spread_pts", "ask_reference_n", "ask_reference_sessions", "point", "digits",
               "ask_provenance", "ask_reference_bucket", "ask_observation_start_utc",
               "ask_observation_end_utc", "ask_profile_sha256", OUTAGE)
OUTAGE_REASON = "斷網錯過"


def outage_from_flags(values) -> list:
    """主 K 線的 master_flags（逗號分隔）→ network_outage 欄：有標記 ⟹ True，否則 None。"""
    out = []
    for value in values:
        flags = value.split(",") if isinstance(value, str) else ()
        out.append(True if OUTAGE in flags else None)
    return out


def outage_mask(column) -> np.ndarray:
    """帳本／行情裡的 network_outage 欄 → 布林陣列；只有真正的 True 算數（None、NaN、缺欄都是 False）。"""
    values = column.to_numpy(dtype=object, na_value=None) if hasattr(column, "to_numpy") else column
    return np.fromiter((v is True or (isinstance(v, np.bool_) and bool(v)) for v in values),
                       dtype=bool, count=len(values))


def bar_row(row: dict) -> dict:
    """寫進帳本的一根 K 線：network_outage 不是 True ⟹ 不帶這個鍵（與舊帳本列逐位元組相同）。"""
    value = row.get(OUTAGE)
    if value is True or (isinstance(value, np.bool_) and bool(value)):
        return {**row, OUTAGE: True}
    return {key: item for key, item in row.items() if key != OUTAGE}


def is_outage_miss(row: dict) -> bool:
    """拒單帳本裡的一筆是否為「斷網錯過」。"""
    return isinstance(row, dict) and row.get(OUTAGE) is True


class IncrementalAuditError(RuntimeError):
    """Fail closed when the incremental path differs from the reference engine."""

    PREFIX = "incremental_bars_audit_mismatch:"

    def __init__(self, detail):
        super().__init__(f"{self.PREFIX} {detail}")


def incremental_options(config):
    """Read strict opt-in settings without coercing malformed config values."""
    enabled = config.get("incremental_bars", False)
    every = config.get("incremental_bars_audit_every", 0)
    if type(enabled) is not bool:
        raise ValueError("incremental_bars 必須為布林值")
    if isinstance(every, bool) or not isinstance(every, numbers.Integral) or every < 0:
        raise ValueError("incremental_bars_audit_every 必須為非負整數")
    return enabled, int(every)


def make_execution(config, strategy):
    enabled, audit_every = incremental_options(config)
    if enabled:
        from .incremental import IncrementalExecution
        rounds = config.get("incremental_bars_audit_rounds", 0)
        if isinstance(rounds, bool) or not isinstance(rounds, numbers.Integral) or rounds < 0:
            raise ValueError("incremental_bars_audit_rounds 必須為非負整數")
        return IncrementalExecution(config, strategy, audit_every=audit_every,
                                    audit_rounds=int(rounds))
    return ForwardExecution(config, strategy)


class ForwardExecution(_Engine):
    def __init__(self, config, strategy):
        self._init_execution(strategy, config["symbol"], config["spec"], config["timeframe"],
                             pd.Timestamp(config["start"]), CostModel(**config["cost"]),
                             Sizing(**config["sizing"]), config["initial_balance"])
        self.cursor = 0
        self.end = self.start
        self.n_decisions = 0
        self._outage_ns = set()
        self._outage_rows = 0

    # ── 斷網錯過（主K線設計 §15）──────────────────────────
    def _sync_outage(self, market: pd.DataFrame):
        """記下帶 network_outage 的分鐘（開盤時刻 ns）。行情只追加 ⟹ 只掃新增的列；變短就整段重掃。"""
        n = len(market)
        if n < self._outage_rows:
            self._outage_ns, self._outage_rows = set(), 0
        if n > self._outage_rows and OUTAGE in market:
            tail = market.iloc[self._outage_rows:]
            mask = outage_mask(tail[OUTAGE])
            if mask.any():
                times = pd.to_datetime(tail["time"], utc=True).dt.as_unit("ns").to_numpy("datetime64[ns]")
                self._outage_ns.update(int(v) for v in times.view("int64")[mask])
        self._outage_rows = n

    def outage_at(self, T: pd.Timestamp) -> bool:
        """判據：決策 K 線最後一分鐘（T − 1 分）帶 network_outage。只看這一分鐘；中段斷網、收盤前已恢復不算。"""
        return (int(T.value) - M1_STEP.value) in self._outage_ns

    def _decide(self, T: pd.Timestamp) -> None:
        pending_before = self.pending
        super()._decide(T)
        if pending_before is not None or self.pending is None:
            return
        ins = self.pending[0]
        if not isinstance(ins, (Open, PlaceOrder)) or not self.outage_at(T):
            return
        # 收盤那一刻本機斷網：現實中下不了單 ⟹ 不新開倉、不新掛單；既有持倉與掛單照常（Modify／Close／
        # CancelOrder 不擋，止損止盈與掛單成交本來就不經這裡）。記一筆在拒單帳本，重放逐筆可重現。
        self.pending = None
        if isinstance(ins, PlaceOrder):
            kind, price = "order", float(ins.price)
        else:
            k = self.cursor - 1
            kind = "open"
            price = float(self.ac[k] if ins.direction == "long" else self.bc[k]) if k >= 0 else None
        row = {"signal_time": T, "bar_time": None, "kind": kind, "direction": ins.direction,
               "reason": OUTAGE_REASON, OUTAGE: True, "price": price}
        if kind == "order":
            row["order_kind"] = ins.kind
        self.rejects.append(row)

    def advance(self, market: pd.DataFrame):
        """market contains the unchanged input prefix and the newly admitted closed bars."""
        end = market["time"].iloc[-1] + M1_STEP
        if end <= self.end:
            raise ValueError("影子行情必須推進")
        self._sync_outage(market)
        previous_end = self.end
        self._set_market(market, end)
        if previous_end == self.start:
            self.cursor = int(market["time"].searchsorted(self.start))
        closes = self.gate._closes(self.tf)
        mask = ((closes["open_time"] >= self.start) & (closes["close_time"] > previous_end)
                & (closes["close_time"] <= end))
        decisions = closes.loc[mask, "close_time"].astype("int64").to_numpy()
        self._process(decisions)
        self.n_decisions += len(decisions)

    def snapshot(self):
        state = self._state()
        equity = self.balance
        if self.pos is not None:
            p = self.pos
            mark = self.bc[self.cursor - 1] if p.dir > 0 else self.ac[self.cursor - 1]
            equity += float((mark - p.entry_price) * p.dir * self.contract * p.lots)
        return {**state, "equity": equity, "n_decisions": self.n_decisions}

    def ledgers(self):
        return {"trades": self.trades, "orders": self.orders, "rejects": self.rejects}
