"""Versioned, validated configuration for the portfolio simulation account."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any, Mapping


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _parse_utc(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("風控 effective_from 必須是 UTC ISO 時間字串")
    fraction = re.search(r"\.(\d+)(?:Z|\+00:00)$", value)
    if fraction and len(fraction.group(1)) > 9:
        raise ValueError("風控 effective_from 最多支援奈秒精度")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("風控 effective_from 必須是有效的 UTC ISO 時間") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError("風控 effective_from 必須使用 UTC 時區")
    return parsed.astimezone(timezone.utc)


def canonical_utc(value: str) -> str:
    parsed = _parse_utc(value)
    fraction = re.search(r"\.(\d+)(?:Z|\+00:00)$", value)
    tail = fraction.group(1) if fraction else ""
    ns = parsed.microsecond * 1000
    if len(tail) > 6:
        ns += int(tail[6:].ljust(3, "0"))
    fractional = f".{ns:09d}".rstrip("0") if ns else ""
    return parsed.strftime("%Y-%m-%dT%H:%M:%S") + fractional + "Z"


def time_ns(value: str) -> int:
    """Convert an ISO-8601 UTC timestamp to integer Unix nanoseconds."""
    parsed = _parse_utc(value)
    fraction = re.search(r"\.(\d+)(?:Z|\+00:00)$", value)
    extra_ns = 0
    if fraction and len(fraction.group(1)) > 6:
        extra_ns = int((fraction.group(1)[6:9]).ljust(3, "0"))
    utc = parsed
    delta = utc - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + utc.microsecond * 1000 + extra_ns


_DEFAULTS = {
    "enabled": False,
    "version": 1,
    "effective_from": "2026-11-26T00:00:00Z",
    "initial_balance": 10000.0,
    "max_trade_risk_pct": 1.0,
    "max_open_risk_pct": 4.0,
    "daily_loss_pct": 3.0,
    "max_drawdown_pct": 15.0,
    "max_positions": 4,
    "max_usd_notional_x": 3.0,
    "stale_minutes": 3,
    "signal_ttl_minutes": 5,
    "risk_buffer_pips": {"EURUSD": 1.6, "XAUUSD": 53.0},
    "priority": [],
    "database": "data/risk/accounts.sqlite3",
    # 手數換算：signal_lots＝照抄管道訊號手數（v1/v2 的行為）；
    # shared_equity＝按風險比例下單的管道，改按共用帳戶淨值等比換算（固定手數的管道照舊）。
    "sizing": "signal_lots",
}

SIZING_MODES = ("signal_lots", "shared_equity")


def _validate_spread_map(value: Any) -> dict[str, float]:
    if not isinstance(value, Mapping):
        raise ValueError("風控 risk_buffer_pips 必須是映射")
    result: dict[str, float] = {}
    for symbol, amount in value.items():
        if not isinstance(symbol, str) or not symbol or isinstance(amount, bool) or not isinstance(amount, (int, float)):
            raise ValueError("風控 risk_buffer_pips 必須是品種到有限非負數的映射")
        try:
            amount = float(amount)
        except (OverflowError, ValueError):
            raise ValueError("風控 risk_buffer_pips 必須是品種到有限非負數的映射") from None
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("風控 risk_buffer_pips 必須是品種到有限非負數的映射")
        result[symbol] = amount
    return result


@dataclass(frozen=True)
class Config:
    enabled: bool
    version: int
    effective_from: str
    initial_balance: float
    max_trade_risk_pct: float
    max_open_risk_pct: float
    daily_loss_pct: float
    max_drawdown_pct: float
    max_positions: int
    max_usd_notional_x: float
    stale_minutes: float
    signal_ttl_minutes: float
    risk_buffer_pips: Mapping[str, float]
    priority: tuple[str, ...]
    database: str
    sizing: str = "signal_lots"

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> "Config":
        if not isinstance(settings, Mapping):
            raise ValueError("風控設定必須是映射")
        block = settings.get("risk_account", {})
        if not isinstance(block, Mapping):
            raise ValueError("risk_account 必須是映射")
        block = dict(block)
        if "spread_fallback_pips" in block:
            raise ValueError("風控點差緩衝請使用 risk_buffer_pips")
        screen = settings.get("screen", {})
        if isinstance(screen, Mapping) and "fixed_spread_pips" in screen:
            explicit = block.get("risk_buffer_pips", {})
            if not isinstance(explicit, Mapping):
                raise ValueError("風控 risk_buffer_pips 必須是映射")
            _validate_spread_map(explicit)
            defaults = screen["fixed_spread_pips"]
            _validate_spread_map(defaults)
            merged = dict(defaults)
            merged.update(explicit)
            block["risk_buffer_pips"] = merged
        return cls.from_dict(block)

    @classmethod
    def from_dict(cls, values: Mapping[str, Any]) -> "Config":
        if not isinstance(values, Mapping):
            raise ValueError("風控設定必須是映射")
        data = dict(_DEFAULTS)
        data.update(values)
        unknown = set(data) - set(_DEFAULTS)
        if unknown:
            raise ValueError(f"風控設定含未知欄位：{', '.join(sorted(map(str, unknown)))}")

        def number(key: str, *, positive: bool = True) -> float:
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"風控 {key} 必須是數字")
            try:
                value = float(value)
            except (OverflowError, ValueError):
                raise ValueError(f"風控 {key} 必須是有限數字") from None
            if not math.isfinite(value) or (value <= 0 if positive else value < 0):
                raise ValueError(f"風控 {key} 必須是有限的{'正' if positive else '非負'}數")
            return value

        def integer(key: str, *, minimum: int = 1) -> int:
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"風控 {key} 必須是大於等於 {minimum} 的整數")
            return value

        if not isinstance(data["enabled"], bool):
            raise ValueError("風控 enabled 必須是布林值")
        version = integer("version")
        effective = canonical_utc(data["effective_from"])
        time_ns(effective)
        for key in ("max_trade_risk_pct", "max_open_risk_pct", "daily_loss_pct", "max_drawdown_pct"):
            if number(key, positive=False) > 100:
                raise ValueError(f"風控 {key} 不得超過 100%")
        for key in ("stale_minutes", "signal_ttl_minutes"):
            number(key, positive=False)
        priority = data["priority"]
        if not isinstance(priority, (list, tuple)) or any(not isinstance(v, str) or not v for v in priority):
            raise ValueError("風控 priority 必須是管道 ID 字串列表")
        if len(set(priority)) != len(priority):
            raise ValueError("風控 priority 不得有重複管道 ID")
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", item) for item in priority):
            raise ValueError("風控 priority 含不合法管道 ID")
        normalized_spreads = _validate_spread_map(data["risk_buffer_pips"])
        if not normalized_spreads:
            raise ValueError("risk_buffer_pips 必須是非空映射")
        db = data["database"]
        if not isinstance(db, str) or not db.strip():
            raise ValueError("風控 database 必須是非空路徑字串")
        if data["sizing"] not in SIZING_MODES:
            raise ValueError(f"風控 sizing 必須是 {' 或 '.join(SIZING_MODES)}")
        return cls(
            data["enabled"], version, effective, number("initial_balance"),
            number("max_trade_risk_pct", positive=False), number("max_open_risk_pct", positive=False), number("daily_loss_pct", positive=False),
            number("max_drawdown_pct", positive=False), integer("max_positions", minimum=0), number("max_usd_notional_x", positive=False),
            number("stale_minutes", positive=False), number("signal_ttl_minutes", positive=False), normalized_spreads,
            tuple(priority), db.strip(), data["sizing"],
        )

    def normalized(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled, "version": self.version, "effective_from": self.effective_from,
            "initial_balance": self.initial_balance, "max_trade_risk_pct": self.max_trade_risk_pct,
            "max_open_risk_pct": self.max_open_risk_pct, "daily_loss_pct": self.daily_loss_pct,
            "max_drawdown_pct": self.max_drawdown_pct, "max_positions": self.max_positions,
            "max_usd_notional_x": self.max_usd_notional_x, "stale_minutes": self.stale_minutes,
            "signal_ttl_minutes": self.signal_ttl_minutes,
            "risk_buffer_pips": dict(sorted(self.risk_buffer_pips.items())),
            "priority": list(self.priority), "database": self.database,
            # 預設值不入雜湊：v1/v2 帳戶已記下的配置雜湊保持不變（重放與遷移鏈都靠它對上）。
            **({"sizing": self.sizing} if self.sizing != "signal_lots" else {}),
        }

    @property
    def config_hash(self) -> str:
        return digest(self.normalized())

    @property
    def effective_ns(self) -> int:
        return time_ns(self.effective_from)

