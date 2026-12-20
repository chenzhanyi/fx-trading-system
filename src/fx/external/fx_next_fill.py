"""fx-next 相容撮合後端（外部驗證專用，不屬本機引擎）。

本模組以子類化 ``fx.backtest.engine._Engine`` 的方式重現 fx-next EURUSD Golden pilot 的撮合與結算，
核心引擎檔（freeze.DEP_FILES）一個位元組都不改，所以影子賬本與凍結策略的依賴指紋不受影響。
本機模式一律走 ``fx.backtest.run_backtest``；這裡的入口 ``run_fx_next_backtest`` 只供外部驗證使用。

語義（與 2026-11-29 補丁 fill_mode="fx-next" 逐筆一致）：
- 只支援 EURUSD，且要求 CostModel(mode='data')；spread_floor_pips 只能是 None 或 2。
- 報價：Ask 四價 = max(Ask, Bid + 2 pip)，Bid 不動（單邊 Ask floor），不經 CostModel.apply。
- 成交價不加滑點（進場、信號平倉、止損、止盈、數據結束平倉都按觸發／報價價）；
  滑點改為結算：每邊 0.2 pip（normal）或 0.4 pip（double），在平倉時從盈虧扣除。
- half-spread 一律記 0（點差已反映在 Ask floor 成交價）；double tier 另按出場那根 M1 的
  原始開盤點差（下限 2 pip）加收一次點差。
- EURUSD 年度 swap 表（fx.external.fx_next_costs）在平倉時入賬。
- 不支援 Modify／PlaceOrder／CancelOrder／分批平倉：判定時直接拒收。
- 相對止損止盈：策略回傳 ``RelativeOpen``，成交時按實際成交價換成絕對止損止盈，再交給原邏輯。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from ..backtest.costs import CostModel, Sizing
from ..backtest.engine import PX, Result, _Engine, _ts
from .fx_next_costs import eurusd_swap_usd
from ..backtest.gate import Gate
from ..backtest.segments import HoldoutPass
from ..backtest.strategy import (CancelOrder, Close, Context, Modify, Open, OrderView, PartialExitView,
                                 PlaceOrder, PositionView, _check_factor)

BACKEND = "fx-next"
SPREAD_FLOOR_PIPS = 2.0
SLIPPAGE_BY_TIER = {"normal": 0.2, "double": 0.4}


@dataclass(frozen=True)
class RelativeOpen:
    """fx-next 相容後端專用的市價開倉：止損／止盈以「相對實際成交價的價格距離」表示（非 pip 數）。

    stop_distance 必填，target_distance 可選，皆須為有限正數。本機引擎不認得此指令。
    """
    direction: str
    stop_distance: float
    target_distance: float | None = None
    indicators: dict = field(default_factory=dict)
    size_factor: float = 1.0

    def __post_init__(self):
        if self.direction not in ("long", "short"):
            raise ValueError(f"方向只能是 long/short，收到 {self.direction!r}")
        if self.stop_distance is None:
            raise ValueError("相對距離模式必須提供 stop_distance")
        for name, value in (("stop_distance", self.stop_distance), ("target_distance", self.target_distance)):
            if value is not None:
                try:
                    valid = not isinstance(value, bool) and math.isfinite(float(value)) and float(value) > 0
                except (OverflowError, TypeError, ValueError):
                    valid = False
                if not valid:
                    raise ValueError(f"{name} 必須是有限正數")
        _check_factor(self.size_factor)


class FxNextEngine(_Engine):
    KIND = {**_Engine.KIND, RelativeOpen: "open"}

    def __init__(self, m1, strategy, *, fx_next_tier="normal", **kwargs):
        self.fx_next_tier = fx_next_tier
        super().__init__(m1, strategy, **kwargs)

    # ── 初始化與報價 ─────────────────────────────────────
    def _init_execution(self, strategy, symbol, spec, timeframe, start, cost, sizing, initial_balance):
        if self.fx_next_tier not in SLIPPAGE_BY_TIER:
            raise ValueError("fx_next_tier 只能是 normal 或 double")
        if symbol != "EURUSD":
            raise ValueError("目前 fx-next 成本與年度 swap 相容模式只支援 EURUSD")
        if cost.spread_floor_pips not in (None, 2, 2.0):
            raise ValueError("fx-next pilot 報價點差下限固定為 2 pip")
        super()._init_execution(strategy, symbol, spec, timeframe, start, cost, sizing, initial_balance)
        self.fill_mode = BACKEND
        self.fx_next_slippage_pips = SLIPPAGE_BY_TIER[self.fx_next_tier]
        self.slip = 0.0                      # 成交價不加滑點；滑點在結算時扣

    def _set_market(self, m1: pd.DataFrame, end: pd.Timestamp):
        self.raw_bid_open = m1["bid_open"].to_numpy("float64")
        self.raw_ask_open = m1["ask_open"].to_numpy("float64")
        if self.cost.mode != "data":
            raise ValueError("fx-next 撮合要求 CostModel(mode='data')")
        m1 = m1.copy()
        floor = self.cost.spread_floor_pips if self.cost.spread_floor_pips is not None else SPREAD_FLOOR_PIPS
        for f in ("open", "high", "low", "close"):
            m1[f"ask_{f}"] = np.round(np.maximum(m1[f"ask_{f}"], m1[f"bid_{f}"] + floor * self.pip), 10)
        self.end = end
        self.t = m1["time"].to_numpy("datetime64[ns]").view("int64")
        (self.bo, self.bh, self.bl, self.bc,
         self.ao, self.ah, self.al, self.ac) = (m1[c].to_numpy("float64") for c in PX)
        self.gate = Gate(m1)

    # ── 判定（複製自 _Engine._decide，加 fx-next 拒收規則與 RelativeOpen）──
    def _decide(self, T: pd.Timestamp) -> None:
        view, upnl_usd = None, 0.0
        if self.pos is not None:
            p = self.pos
            k = self.cursor - 1
            mark = self.bc[k] if p.dir > 0 else self.ac[k]
            diff = float((mark - p.entry_price) * p.dir)
            upnl_usd = diff * self.contract * p.lots
            view = PositionView("long" if p.dir > 0 else "short", p.entry_time, p.entry_price,
                                p.lots, p.stop, p.target, diff / self.pip, p.entry_lots,
                                tuple(PartialExitView(x["time"], x["price"], x["lots"], x["pnl_pips"], x["pnl_usd"])
                                      for x in p.partials))
        oview = None
        if self.order is not None:
            o = self.order
            oi = o.ins
            oview = OrderView(oi.kind, oi.direction, float(oi.price), float(oi.stop),
                              None if oi.target is None else float(oi.target), float(oi.size_factor),
                              o.signal_time, oi.expire_at, o.bars_left)
        ctx = Context(self.gate, self.symbol, self.tf, view, self.balance + upnl_usd,
                      self.spec.get("digits"), self.closed_views, oview)
        ins = self.strategy.on_bar(ctx)
        if ins is None:
            return
        if not isinstance(ins, (Open, RelativeOpen, Modify, Close, PlaceOrder, CancelOrder)):
            raise TypeError(f"策略返回了未知指令 {ins!r}")
        opening = (Open, RelativeOpen, PlaceOrder)
        why = None
        if isinstance(ins, (Modify, PlaceOrder, CancelOrder)):
            why = "fx-next pilot 暫不支援改單或掛單語義"
        elif isinstance(ins, Close) and ins.fraction != 1.0:
            why = "fx-next pilot 暫不支援分批平倉"
        elif self.pending is not None:
            why = "已有待成交指令"
        elif isinstance(ins, opening) and self.pos is not None:
            why = "已有持倉"
        elif not isinstance(ins, opening) and self.pos is None:
            why = "無持倉"
        if why:
            self._reject(ins, T, None, why)
        else:
            self.pending = (ins, T)

    # ── 成交 ────────────────────────────────────────────
    def _fill_pending(self, i: int) -> None:
        ins, T = self.pending
        if isinstance(ins, RelativeOpen):
            d = 1 if ins.direction == "long" else -1
            price = float(self.ao[i] if d > 0 else self.bo[i])        # 與原邏輯同一成交價（self.slip == 0）
            stop = price - d * float(ins.stop_distance)
            tgt = None if ins.target_distance is None else price + d * float(ins.target_distance)
            if not math.isfinite(stop) or (tgt is not None and not math.isfinite(tgt)):
                self.pending = None
                return self._reject(ins, T, _ts(self.t[i]), "相對止損/止盈距離解析後價格非有限值")
            self.pending = (Open(ins.direction, stop=stop, target=tgt, indicators=ins.indicators,
                                 size_factor=ins.size_factor), T)
        opened_before = self.n_trades
        super()._fill_pending(i)
        if self.pos is not None and self.n_trades != opened_before:
            self.pos.entry_spread_pips = 0.0
            self.pos.entry_slip_pips = self.fx_next_slippage_pips

    # ── 平倉與記帳（複製自 _Engine._close，加 fx-next 結算）────────
    def _close(self, idx, price, reason, exit_half, exit_slip, exit_time, *, extra,
               full_last=False, note="", exit_signal_time=None, exit_indicators=None, fraction=None) -> None:
        exit_half, exit_slip = 0.0, self.fx_next_slippage_pips
        p = self.pos
        if full_last:
            mfe, mae = self._excursion(p.entry_i, idx + 1, [])
        else:
            op = self.bo[idx] if p.dir > 0 else self.ao[idx]
            if p.intrabar and idx == p.entry_i:
                op = p.entry_price
            mfe, mae = self._excursion(p.entry_i, idx, [op, *extra])
        if p.partials or fraction is not None or p.entry_order is not None:   # fx-next 拒收這些指令，不可達
            raise RuntimeError("fx-next 後端不支援分批平倉或掛單入場")
        price, exit_half = float(price), float(exit_half)
        diff = (price - p.entry_price) * p.dir
        money_per_pip = self.pip * self.contract * p.lots
        pnl_usd = diff * self.contract * p.lots
        pnl_pips = diff / self.pip
        slip_pips = p.entry_slip_pips + exit_slip
        extra_spread = 0.0
        if self.fx_next_tier == "double":
            raw_spread = max(0.0, (self.raw_ask_open[idx] - self.raw_bid_open[idx]) / self.pip)
            extra_spread = max(raw_spread, SPREAD_FLOOR_PIPS)
        swap_usd, swap_nights = eurusd_swap_usd(p.dir, p.lots, self.contract, p.entry_time, exit_time)
        pnl_usd -= (extra_spread + slip_pips) * money_per_pip - swap_usd
        pnl_pips -= extra_spread + slip_pips - swap_usd / money_per_pip
        base_cost_pips = p.entry_spread_pips + exit_half + slip_pips + extra_spread
        cost_pips = base_cost_pips - (swap_usd / money_per_pip if money_per_pip else 0.0)
        cost_usd = base_cost_pips * money_per_pip - swap_usd
        commission = 0.0
        if self.cost.commission_usd_per_lot > 0:
            commission = self.cost.commission_usd_per_lot * p.lots
            commission_pips = commission / money_per_pip
            pnl_usd -= commission
            pnl_pips -= commission_pips
            cost_pips += commission_pips
            cost_usd += commission
        self.balance += pnl_usd
        rec = {
            "trade_id": p.trade_id, "symbol": self.symbol, "direction": "long" if p.dir > 0 else "short",
            "signal_time": p.signal_time, "entry_time": p.entry_time, "entry_price": p.entry_price,
            "lots": p.lots, "size_factor": p.size_factor, "initial_stop": p.initial_stop, "initial_target": p.initial_target,
            "stop": p.stop, "target": p.target, "modifications": [dict(m) for m in p.modifications],
            "exit_signal_time": exit_signal_time, "exit_time": exit_time, "exit_price": float(price),
            "exit_reason": reason, "exit_note": note, "indicators": p.indicators,
            "exit_indicators": dict(exit_indicators or {}), "regime": None,
            "entry_spread_pips": p.entry_spread_pips, "exit_spread_pips": float(exit_half),
            "slippage_pips": slip_pips, "cost_pips": cost_pips,
            "spread_cost_usd": (p.entry_spread_pips + exit_half + extra_spread) * money_per_pip,
            "slippage_usd": slip_pips * money_per_pip, "cost_usd": cost_usd,
            "pnl_pips": pnl_pips, "pnl_usd": pnl_usd, "mfe_pips": mfe, "mae_pips": mae,
            "balance_after": self.balance,
        }
        rec["quote_floor_pips"] = SPREAD_FLOOR_PIPS
        rec["quoted_entry_spread_pips"] = float((self.ao[p.entry_i] - self.bo[p.entry_i]) / self.pip)
        rec["quoted_exit_spread_pips"] = float((self.ao[idx] - self.bo[idx]) / self.pip)
        risk_usd = abs(p.entry_price - p.initial_stop) * self.contract * p.lots
        rec.update({"fx_next_tier": self.fx_next_tier, "extra_spread_cost_pips": extra_spread,
                    "swap_usd": swap_usd, "swap_nights": swap_nights,
                    "swap_pips": swap_usd / money_per_pip if money_per_pip else 0.0,
                    "net_r": pnl_usd / risk_usd if risk_usd else None,
                    "r_multiple": pnl_usd / risk_usd if risk_usd else None})
        if self.cost.commission_usd_per_lot > 0:
            rec["commission_usd"] = commission
        self.trades.append(rec)
        self._closed_view(self.trades[-1])
        self.pos = None

    # ── 狀態與參數 ──────────────────────────────────────
    def _state(self) -> dict:
        state = super()._state()
        if self.pending is not None and isinstance(self.pending[0], RelativeOpen):
            ins, T = self.pending
            pend = {"kind": "open", "signal_time": T, "direction": ins.direction, "stop": None, "target": None,
                    "indicators": ins.indicators, "size_factor": ins.size_factor,
                    "stop_distance": ins.stop_distance}
            if ins.target_distance is not None:
                pend["target_distance"] = ins.target_distance
            state["pending"] = pend
        return state

    def _params(self) -> dict:
        params = super()._params()
        tail = {k: params.pop(k) for k in ("commission_usd_per_lot", "trade_through_pips") if k in params}
        params["fill_mode"] = BACKEND
        params["fx_next_tier"] = self.fx_next_tier
        params["fx_next_spread_floor_pips"] = SPREAD_FLOOR_PIPS
        params["fx_next_slippage_per_side_pips"] = self.fx_next_slippage_pips
        params["fx_next_spread_multiplier"] = 1 if self.fx_next_tier == "normal" else 2
        params["fx_next_semantics"] = ("market_open_entries; one_sided_ask_floor; stop_target_and_market_close; "
                                       "static_positions; EURUSD_annual_swap")
        params["fx_next_limitations"] = ["pending_orders", "stop_modifications", "partial_exits", "non_EURUSD_swap"]
        params.update(tail)
        return params


def run_fx_next_backtest(m1: pd.DataFrame, strategy, *, symbol: str, spec: dict, timeframe: str,
                         start=None, end=None, cost: CostModel = CostModel(), sizing: Sizing = Sizing(),
                         initial_balance: float = 10000.0, snapshots=(), segments: dict | None = None,
                         holdout: HoldoutPass | None = None, fx_next_tier: str = "normal") -> Result:
    """以 fx-next 相容撮合跑一條管道；參數同 fx.backtest.run_backtest，另加 fx_next_tier（normal/double）。

    只支援 EURUSD、CostModel(mode='data')；不支援掛單、改單、分批平倉。保留段守衛與 run_backtest 相同。
    """
    if not math.isfinite(initial_balance) or initial_balance <= 0:
        raise ValueError("初始資金必須為正")
    return FxNextEngine(m1, strategy, symbol=symbol, spec=spec, timeframe=timeframe, start=start,
                        end=end, cost=cost, sizing=sizing, initial_balance=initial_balance,
                        snapshots=snapshots, segments=segments, holdout=holdout,
                        fx_next_tier=fx_next_tier).run()
