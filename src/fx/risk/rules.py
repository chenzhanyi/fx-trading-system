"""Pure, deterministic account risk decisions."""
from __future__ import annotations

from dataclasses import dataclass, field
import math

from .config import Config


@dataclass(frozen=True)
class Holding:
    count: int = 0
    open_risk_usd: float = 0.0
    usd_long: float = 0.0
    usd_short: float = 0.0


@dataclass(frozen=True)
class RiskState:
    equity: float
    day_start_equity: float
    peak_equity: float
    halted: bool = False
    daily_locked: bool = False
    holdings: Holding = field(default_factory=Holding)
    recovery_ready: bool = True
    manual_mode: str = "allow"


@dataclass(frozen=True)
class Intent:
    kind: str
    symbol: str
    direction: str
    price: float
    stop: float | None
    lots: float
    contract_size: float
    pip_size: float
    signal_ns: int
    expiry_ns: int | None = None


@dataclass(frozen=True)
class Market:
    decision_ns: int
    recv_ns: int | None = None
    reliable: bool = True
    ready: bool = True
    affected_quotes: tuple[dict, ...] = ()
    quote_reason: str | None = None


@dataclass(frozen=True)
class Decision:
    accepted: bool
    reason: str
    reasons: tuple[str, ...]
    risk_usd: float = 0.0
    usd_notional: float = 0.0


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def quote_is_stale(decision_ns: object, recv_ns: object, stale_minutes: object) -> bool:
    """Shared inclusive-threshold age check for every quote valuation path."""
    if (isinstance(decision_ns, bool) or not isinstance(decision_ns, int)
            or isinstance(recv_ns, bool) or not isinstance(recv_ns, int)
            or not _finite(stale_minutes)):
        return False
    return decision_ns - recv_ns > float(stale_minutes) * 60 * 1_000_000_000


def decide(state: RiskState, intent: Intent, market: Market, cfg: Config) -> Decision:
    """Evaluate an intent without mutating state; reasons follow fixed priority."""
    kind = intent.kind.lower() if isinstance(intent.kind, str) else ""
    # Existing protection, close/reduce and reservation releases are unconditional.
    if kind in {"reduce", "release", "protective", "stop", "take_profit"}:
        return Decision(True, "accepted", ())

    h = state.holdings if isinstance(state.holdings, Holding) else Holding(-1, -1, -1, -1)
    financial_ok = all(_finite(v) for v in (state.equity, state.day_start_equity, state.peak_equity))
    count_ok = isinstance(h.count, int) and not isinstance(h.count, bool) and h.count >= 0
    holdings_ok = count_ok and all(_finite(v) and float(v) >= 0 for v in
                                   (h.open_risk_usd, h.usd_long, h.usd_short))
    state_ok = financial_ok and holdings_ok
    market_time_ok = (isinstance(market.decision_ns, int) and not isinstance(market.decision_ns, bool)
                      and isinstance(market.recv_ns, int) and not isinstance(market.recv_ns, bool))
    valid_symbol = isinstance(intent.symbol, str) and intent.symbol in {"EURUSD", "XAUUSD"}
    correct_stop = (_finite(intent.price) and _finite(intent.stop) and intent.stop > 0 and
                    ((intent.direction == "long" and intent.stop < intent.price)
                     or (intent.direction == "short" and intent.stop > intent.price)))
    intent_ok = (kind == "open" and valid_symbol and isinstance(intent.direction, str) and intent.direction in {"long", "short"}
                 and all(_finite(v) and float(v) > 0 for v in
                         (intent.price, intent.lots, intent.contract_size, intent.pip_size))
                 and correct_stop and isinstance(intent.signal_ns, int) and not isinstance(intent.signal_ns, bool)
                 and (intent.expiry_ns is None or (isinstance(intent.expiry_ns, int) and not isinstance(intent.expiry_ns, bool))))
    valid = state_ok and intent_ok and market_time_ok

    reasons: list[str] = []
    if state.halted:
        reasons.append("halted")
    if state.manual_mode != "allow":
        reasons.append("manual_reduce_only" if state.manual_mode == "reduce_only" else "manual_halted")
    if not state.recovery_ready:
        reasons.append("recovery_pending")
    if not state_ok or not intent_ok:
        reasons.append("invalid_data")
    if isinstance(intent.symbol, str) and intent.symbol not in {"EURUSD", "XAUUSD"}:
        reasons.append("unknown_symbol")
    market_unavailable = (not market_time_ok or not market.ready or not market.reliable
                          or market.quote_reason in {"missing", "unreliable"}
                          or bool(market.affected_quotes))
    if market_time_ok and market.recv_ns > market.decision_ns:
        market_unavailable = True
    if market_unavailable:
        reasons.append("market_unavailable")
    if market_time_ok and quote_is_stale(market.decision_ns, market.recv_ns, cfg.stale_minutes):
        reasons.append("market_stale")
    expiry_ok = intent.expiry_ns is None or (isinstance(intent.expiry_ns, int) and not isinstance(intent.expiry_ns, bool))
    if isinstance(intent.signal_ns, int) and not isinstance(intent.signal_ns, bool) and market_time_ok and expiry_ok:
        expiry = intent.expiry_ns if intent.expiry_ns is not None else intent.signal_ns + cfg.signal_ttl_minutes * 60 * 1_000_000_000
        if market.decision_ns > expiry:
            reasons.append("signal_expired")

    risk_usd = usd_notional = 0.0
    if valid:
        spread = cfg.risk_buffer_pips.get(intent.symbol)
        if spread is None or not _finite(spread) or spread < 0:
            reasons.append("invalid_data")
        else:
            distance = abs(float(intent.price) - float(intent.stop)) + float(spread) * float(intent.pip_size)
            risk_usd = distance * float(intent.lots) * float(intent.contract_size)
            # The account limits USD quote notional independently by USD direction.
            usd_notional = float(intent.price) * float(intent.lots) * float(intent.contract_size)
            if not math.isfinite(risk_usd) or not math.isfinite(usd_notional):
                risk_usd = usd_notional = 0.0
                reasons.append("invalid_data")

    if financial_ok:
        if state.daily_locked or state.equity <= state.day_start_equity * (1 - cfg.daily_loss_pct / 100):
            reasons.append("daily_loss_limit")
        if state.equity <= state.peak_equity * (1 - cfg.max_drawdown_pct / 100):
            reasons.append("max_drawdown")
    if kind == "open" and count_ok and h.count + 1 > cfg.max_positions:
        reasons.append("max_positions")
    if state_ok:
        if risk_usd and risk_usd > state.equity * cfg.max_trade_risk_pct / 100:
            reasons.append("single_trade_risk")
        if valid and h.open_risk_usd + risk_usd > state.equity * cfg.max_open_risk_pct / 100:
            reasons.append("total_open_risk")
        if valid:
            # EURUSD/XAUUSD longs are short USD; shorts are long USD.
            short_usd = intent.direction == "long"
            current = h.usd_short if short_usd else h.usd_long
            if current + usd_notional > state.equity * cfg.max_usd_notional_x:
                reasons.append("usd_short_exposure" if short_usd else "usd_long_exposure")

    ordered = tuple(dict.fromkeys(reasons))
    return Decision(not ordered, ordered[0] if ordered else "accepted", ordered, risk_usd, usd_notional)

