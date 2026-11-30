"""實盤並軌 P4：下單網關的組合風控——按真實淨值算手數、新增風險閘門、單策略熔斷，全部可由帳本重算。

純函數（無 I/O、無時鐘；輸入全部寫進網關帳本，``replay_decisions`` 用同一套函數重算）：

- ``parse_risk``：``config/settings.yaml`` 的 ``live_gateway.risk`` → ``RiskConfig``；任何一處不合即拒（fail closed）。
- ``value_per_unit``：每手、每 1.0 價格變動值多少帳戶幣。計價幣 = 帳戶幣 ⟹ 合約大小；否則用 EA 快照裡的
  換匯品種中間價（帳戶幣+計價幣，如 USDJPY ⟹ 除；計價幣+帳戶幣，如 GBPUSD ⟹ 乘）；找不到 ⟹ 不算（拒）。
- ``size_base``：手數公式（見下）。
- ``evaluate``：一次新增風險決定。內部調用 ``fx.risk.rules.decide``（裁定的單筆、總止損、日虧、回撤、
  倉數、美元同向名義、行情陳舊；不另寫一份），再加網關特有的三條：全停旗標、單策略熔斷、同事策略合計上限。

手數公式（risk 模式）::

    每手風險 = (|入場價 − 止損| + 風險緩衝點數 × 點大小) × value_per_unit
    風險%   = min(單筆風險% × size_factor, 單筆風險上限%)      # fx-next：單筆風險% = min(目標的 risk_pct, 組合單筆%)
    手數    = floor_步長(真實淨值 × 風險% ÷ 100 ÷ 每手風險)，再夾到 min(券商 lot_max, 登記表 max_lots)（向下）
    低於券商最小手 ⟹ 不開，記原因（永不進位）

  緩衝與 rules.decide 計單筆風險用的是同一個數，所以算出的手數一定過得了單筆 1% 這一條。
  fixed 模式（演練管道）：手數 = base_lots × size_factor（同 P3）。部分平倉、加倉 leg 照 P3：
  目標手數 = 該 leg 開倉時算出的基準手數 × remaining_fraction（基準存在 leg 上，之後不隨淨值變動重算）。

狀態 ``RiskBook``（只由網關帳本事件改變；網關重啟時重放即恢復）：
  UTC 日起始淨值、回撤參考峰值、全停旗標（回撤達上限 ⟹ 持久，需 ``fx live gateway resume``）、
  當日虧損鎖（下一個 UTC 日自動解除）、已平倉交易（熔斷用）、單策略熔斷旗標。
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..backtest.costs import floor_lots
from ..risk import rules as R
from ..risk.config import Config as RulesConfig

INPUT_VERSION = 1
NEW_RISK = ("new_risk", "widen")
RISK_EVENTS = ("risk_day", "risk_peak", "risk_halt", "risk_resume", "risk_daily_lock", "closed_baseline",
               "trade_closed", "breaker_trip", "breaker_clear", "risk_decision")
PEAK_STEP = 1e-4                       # 回撤參考峰值上漲超過 0.01% 才記一筆（帳本不被每份快照刷屏）

REASON_TEXT = {
    "config_mismatch": "風控設定雜湊不符",
    "sizing_mismatch": "手數與公式重算不符",
    "account_currency": "帳戶幣別不是美元（規則以美元計）",
    "unvalued_holding": "帳戶裡有無法估值的票據（品種未登記或缺換匯報價）",
    "breaker_daily": "本策略當日已實現虧損達熔斷線（下一個 UTC 日自動解除）",
    "breaker_consecutive": "本策略連續虧損筆數達熔斷線（需人工恢復）",
    "halted": "全帳戶全停（峰值回撤達上限，需人工恢復）",
    "recovery_pending": "帳戶恢復未完成",
    "invalid_data": "輸入不完整或不合法（例如沒有止損、止損在錯側）",
    "unknown_symbol": "品種不在風控規則範圍",
    "market_unavailable": "行情未確認（報價尚未見到跳動或不可用）",
    "market_stale": "行情陳舊（報價超過時限沒有跳動）",
    "signal_expired": "信號已過期",
    "daily_loss_limit": "帳戶當日虧損達上限（UTC 日）",
    "max_drawdown": "峰值回撤達上限",
    "max_positions": "持倉與掛單數已達上限",
    "single_trade_risk": "單筆風險超過上限",
    "total_open_risk": "總止損風險超過上限",
    "usd_short_exposure": "美元空頭名義超過淨值倍數上限",
    "usd_long_exposure": "美元多頭名義超過淨值倍數上限",
    "colleague_cap": "同事策略合計風險超過總額度的上限份額",
}


class RiskConfigError(ValueError):
    pass


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def utc_day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")


def text(reasons) -> str:
    return "；".join(REASON_TEXT.get(r, r) for r in reasons)


# ── 設定 ───────────────────────────────────────────────
@dataclass(frozen=True)
class RiskConfig:
    per_trade_risk_pct: float = 1.0
    max_open_risk_pct: float = 4.0
    daily_loss_pct: float = 3.0
    max_drawdown_pct: float = 15.0
    max_positions: int = 4
    max_usd_notional_x: float = 3.0
    stale_market_s: float = 180.0
    colleague_share: float = 0.5
    breaker_daily_loss_pct: float = 1.5
    breaker_consecutive_losses: int = 6
    risk_buffer_pips: dict = field(default_factory=lambda: {"EURUSD": 1.6, "XAUUSD": 53.0})

    def normalized(self) -> dict:
        return {"per_trade_risk_pct": self.per_trade_risk_pct, "max_open_risk_pct": self.max_open_risk_pct,
                "daily_loss_pct": self.daily_loss_pct, "max_drawdown_pct": self.max_drawdown_pct,
                "max_positions": self.max_positions, "max_usd_notional_x": self.max_usd_notional_x,
                "stale_market_s": self.stale_market_s, "colleague_share": self.colleague_share,
                "breaker": {"daily_loss_pct": self.breaker_daily_loss_pct,
                            "consecutive_losses": self.breaker_consecutive_losses},
                "risk_buffer_pips": dict(sorted(self.risk_buffer_pips.items()))}

    @property
    def config_hash(self) -> str:
        return digest(self.normalized())


def rules_config(norm: dict) -> RulesConfig:
    """把網關風控設定（normalized 形式）換成 fx.risk.rules 用的 Config（同一套規則函數）。"""
    return RulesConfig.from_dict({
        "enabled": True, "max_trade_risk_pct": norm["per_trade_risk_pct"],
        "max_open_risk_pct": norm["max_open_risk_pct"], "daily_loss_pct": norm["daily_loss_pct"],
        "max_drawdown_pct": norm["max_drawdown_pct"], "max_positions": norm["max_positions"],
        "max_usd_notional_x": norm["max_usd_notional_x"], "stale_minutes": norm["stale_market_s"] / 60.0,
        "signal_ttl_minutes": 5, "risk_buffer_pips": norm["risk_buffer_pips"]})


_KEYS = {"per_trade_risk_pct", "max_open_risk_pct", "daily_loss_pct", "max_drawdown_pct", "max_positions",
         "max_usd_notional_x", "stale_market_s", "colleague_share", "breaker", "risk_buffer_pips"}


def _number(v, where, *, lo=0.0, hi=None, lo_open=True):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        raise RiskConfigError(f"{where} 必須是有限數字")
    v = float(v)
    if (v <= lo if lo_open else v < lo) or (hi is not None and v > hi):
        raise RiskConfigError(f"{where} 超出範圍")
    return v


def _int(v, where, lo):
    if isinstance(v, bool) or not isinstance(v, int) or v < lo:
        raise RiskConfigError(f"{where} 必須是 ≥ {lo} 的整數")
    return v


def parse_risk(block) -> RiskConfig:
    """None ⟹ 裁定的預設數值；有任何未知鍵、型別或範圍不合 ⟹ RiskConfigError（網關拒絕啟動）。"""
    if block is None:
        return RiskConfig()
    if not isinstance(block, dict):
        raise RiskConfigError("必須是映射")
    unknown = set(block) - _KEYS
    if unknown:
        raise RiskConfigError(f"未知欄位 {sorted(unknown)}")
    d = RiskConfig()
    get = lambda k: block.get(k, getattr(d, k))          # noqa: E731
    br = block.get("breaker", {})
    if not isinstance(br, dict) or set(br) - {"daily_loss_pct", "consecutive_losses"}:
        raise RiskConfigError("breaker 只能有 daily_loss_pct、consecutive_losses")
    buf = block.get("risk_buffer_pips", d.risk_buffer_pips)
    if not isinstance(buf, dict) or not buf:
        raise RiskConfigError("risk_buffer_pips 必須是非空的 品種 → 點數")
    bufn = {}
    for k, v in buf.items():
        if not isinstance(k, str) or not k:
            raise RiskConfigError("risk_buffer_pips 的鍵必須是品種名")
        bufn[k] = _number(v, f"risk_buffer_pips.{k}", lo=0.0, lo_open=False)
    cfg = RiskConfig(
        per_trade_risk_pct=_number(get("per_trade_risk_pct"), "per_trade_risk_pct", hi=100),
        max_open_risk_pct=_number(get("max_open_risk_pct"), "max_open_risk_pct", hi=100),
        daily_loss_pct=_number(get("daily_loss_pct"), "daily_loss_pct", hi=100),
        max_drawdown_pct=_number(get("max_drawdown_pct"), "max_drawdown_pct", hi=100),
        max_positions=_int(get("max_positions"), "max_positions", 0),
        max_usd_notional_x=_number(get("max_usd_notional_x"), "max_usd_notional_x", hi=1000),
        stale_market_s=_number(get("stale_market_s"), "stale_market_s", hi=3600),
        colleague_share=_number(get("colleague_share"), "colleague_share", hi=1.0),
        breaker_daily_loss_pct=_number(br.get("daily_loss_pct", d.breaker_daily_loss_pct),
                                       "breaker.daily_loss_pct", hi=100),
        breaker_consecutive_losses=_int(br.get("consecutive_losses", d.breaker_consecutive_losses),
                                        "breaker.consecutive_losses", 1),
        risk_buffer_pips=bufn)
    if cfg.per_trade_risk_pct > cfg.max_open_risk_pct:
        raise RiskConfigError("per_trade_risk_pct 不得大於 max_open_risk_pct")
    try:
        rules_config(cfg.normalized())
    except ValueError as exc:
        raise RiskConfigError(str(exc)) from exc
    return cfg


# ── 換算與手數 ─────────────────────────────────────────
def _quote_ok(q) -> bool:
    try:
        b, a = float(q["bid"]), float(q["ask"])
    except (KeyError, TypeError, ValueError):
        return False
    return math.isfinite(b) and math.isfinite(a) and 0 < b <= a


def value_per_unit(sym: str, spec: dict | None, account_ccy: str, quotes: dict) -> tuple[float | None, str | None]:
    """每手、每 1.0 價格變動的帳戶幣價值。quotes：系統品種 → {bid, ask}。"""
    if not spec:
        return None, f"{sym} 沒有品種規格（config/symbols.yaml）"
    try:
        contract = float(spec["contract_size"])
    except (KeyError, TypeError, ValueError):
        return None, f"{sym} 規格缺合約大小"
    q = spec.get("quote_currency")
    if not isinstance(q, str) or not q or not contract > 0:
        return None, f"{sym} 規格缺計價幣或合約大小不合法"
    if q == account_ccy:
        return contract, None
    for pair, inverse in ((account_ccy + q, True), (q + account_ccy, False)):
        qt = quotes.get(pair)
        if qt is not None and _quote_ok(qt):
            mid = (float(qt["bid"]) + float(qt["ask"])) / 2
            return contract * (1.0 / mid if inverse else mid), None
    return None, f"{sym} 以 {q} 計價，EA 快照裡沒有 {account_ccy}{q} 或 {q}{account_ccy} 的報價可換算"


def size_base(s: dict) -> dict:
    """手數公式（見模組說明）。s 全部是可落帳本的純數據；返回 {lots, reason, per_lot, pct, raw}。"""
    step, lmin, lmax = float(s["lot_step"]), float(s["lot_min"]), float(s["lot_max"])
    sf = float(s["size_factor"])
    out = {"lots": 0.0, "reason": None, "per_lot": None, "pct": None, "raw": None}
    if s["mode"] == "fixed":
        raw = float(s["fixed_lots"]) * sf
    else:
        price, stop = s.get("price"), s.get("stop")
        if not stop or not price or abs(float(price) - float(stop)) <= 0:
            out["reason"] = "沒有止損或止損距離為零，不能按風險算手數"
            return out
        vpu, why = value_per_unit(s["symbol"], s.get("spec"), s["account_ccy"], s.get("quotes") or {})
        if vpu is None:
            out["reason"] = why
            return out
        equity = float(s["equity"])
        if not math.isfinite(equity) or equity <= 0:
            out["reason"] = "沒有有效的帳戶淨值"
            return out
        per_lot = (abs(float(price) - float(stop)) + float(s["buffer_price"])) * vpu
        pct = min(float(s["risk_pct"]) * sf, float(s["cap_pct"]))
        raw = equity * pct / 100.0 / per_lot
        out.update(per_lot=per_lot, pct=pct)
    out["raw"] = raw
    lots = floor_lots(raw, step)
    cap = min(lmax, float(s["max_lots"])) if s.get("max_lots") else lmax
    if lots > cap + 1e-12:
        lots = floor_lots(cap, step)
    out["lots"] = lots
    if lots < lmin - 1e-9:
        out["reason"] = f"手數 {lots} 低於最小手 {lmin}（不進位），不開"
    return out


# ── 決定（純函數）────────────────────────────────────────
def _item_values(it: dict, inp: dict, rc: RiskConfig | dict):
    """(風險, 美元多頭名義, 美元空頭名義, 錯誤)。風險 = 入場到止損的虧損距離 + 緩衝；止損已鎖利 ⟹ 0；
    沒有止損 ⟹ 按單筆上限計（並在決定裡標出）。"""
    norm = rc
    spec = (inp["specs"] or {}).get(it["sym"])
    vpu, why = value_per_unit(it["sym"], spec, inp["account"]["currency"], inp["quotes"])
    if vpu is None:
        return None, 0.0, 0.0, why
    pip = float(spec["pip_size"])
    buf = float(norm["risk_buffer_pips"].get(it["sym"], 0.0)) * pip
    lots, entry, sl = float(it["lots"]), float(it["entry"]), float(it["sl"] or 0.0)
    long = it["side"] == "long"
    if sl <= 0:
        risk = float(inp["account"]["equity"]) * norm["per_trade_risk_pct"] / 100.0
    else:
        loss = (entry - sl) if long else (sl - entry)
        risk = 0.0 if loss <= 0 else (loss + buf) * lots * vpu
    contract = float(spec["contract_size"])
    q, base = spec.get("quote_currency"), it["sym"][:3]
    usd_long = usd_short = 0.0
    if q == "USD":
        n = float(it["mark"]) * lots * contract
        if long:
            usd_short = n
        else:
            usd_long = n
    elif base == "USD":
        n = lots * contract
        if long:
            usd_long = n
        else:
            usd_short = n
    return risk, usd_long, usd_short, None


def aggregate(inp: dict) -> dict:
    norm = inp["cfg"]
    h = {"count": 0, "open_risk": 0.0, "usd_long": 0.0, "usd_short": 0.0, "colleague_risk": 0.0,
         "stopless": [], "unvalued": []}
    for it in inp["items"]:
        risk, ul, us, why = _item_values(it, inp, norm)
        h["count"] += 1
        if why:
            h["unvalued"].append(f"{it.get('ref')}：{why}")
            continue
        h["open_risk"] += risk
        h["usd_long"] += ul
        h["usd_short"] += us
        if not it["sl"]:
            h["stopless"].append(it.get("ref"))
        if it.get("fx_next"):
            h["colleague_risk"] += risk
    for k in ("open_risk", "usd_long", "usd_short", "colleague_risk"):
        h[k] = round(h[k], 6)
    return h


def evaluate(inp: dict) -> dict:
    """一次新增風險決定。inp 由網關組裝並原樣落帳本；同一份 inp 永遠得到同一個結果。"""
    norm = inp["cfg"]
    reasons: list[str] = []
    if inp.get("cfg_hash") != digest(norm):
        reasons.append("config_mismatch")
    it = inp["intent"]
    sz = inp.get("sizing")
    if sz is not None:
        base = size_base(sz)
        want = floor_lots(base["lots"] * float(sz.get("frac", 1.0)), float(sz["lot_step"]))
        if base["reason"] or abs(want - float(it["lots"])) > 1e-9:
            reasons.append("sizing_mismatch")
    acct = inp["account"]
    if acct["currency"] != "USD":
        reasons.append("account_currency")
    if inp["strategy"].get("breaker"):
        reasons.append(inp["strategy"]["breaker"])
    h = aggregate(inp)
    if h["unvalued"]:
        reasons.append("unvalued_holding")
    state = R.RiskState(equity=float(acct["equity"]), day_start_equity=float(acct["day_start_equity"]),
                        peak_equity=float(acct["drawdown_ref"]), halted=bool(acct["halted"]),
                        daily_locked=bool(acct["daily_locked"]),
                        holdings=R.Holding(h["count"], h["open_risk"], h["usd_long"], h["usd_short"]))
    spec = (inp["specs"] or {}).get(it["symbol"]) or {}
    m = inp["market"]
    intent = R.Intent(kind="open", symbol=it["symbol"], direction=it["direction"], price=float(it["price"]),
                      stop=None if not it["stop"] else float(it["stop"]), lots=float(it["lots"]),
                      contract_size=float(spec.get("contract_size") or 0.0),
                      pip_size=float(spec.get("pip_size") or 0.0), signal_ns=int(m["decision_ns"]))
    market = R.Market(decision_ns=int(m["decision_ns"]), recv_ns=m["recv_ns"])
    d = R.decide(state, intent, market, rules_config(norm))
    reasons.extend(d.reasons)
    if inp["strategy"].get("engine") == "fx_next":
        cap = float(acct["equity"]) * norm["max_open_risk_pct"] / 100.0 * norm["colleague_share"]
        if h["colleague_risk"] + d.risk_usd > cap + 1e-9:
            reasons.append("colleague_cap")
    reasons = list(dict.fromkeys(reasons))
    return {"accepted": not reasons, "reasons": reasons, "lots": float(it["lots"]),
            "risk": round(d.risk_usd, 6), "usd_notional": round(d.usd_notional, 6),
            "holding": {k: h[k] for k in ("count", "open_risk", "usd_long", "usd_short", "colleague_risk")},
            "stopless": h["stopless"]}


# ── 狀態（由帳本事件重放）──────────────────────────────
class RiskBook:
    def __init__(self, cfg: RiskConfig):
        self.cfg = cfg
        self.day: str | None = None
        self.day_start_equity: float | None = None
        self.drawdown_ref: float | None = None
        self.lifetime_peak: float | None = None
        self.halted: dict | None = None
        self.daily_locked: str | None = None          # 鎖住的 UTC 日
        self.baseline: set | None = None              # 首次接上 P4 時已有的歷史票據（不計熔斷）
        self.trades: dict[int, dict] = {}             # ticket → 已平倉段
        self.breakers: dict[str, dict] = {}           # sid → {rule: detail}
        self.streak_since: dict[str, list] = {}       # sid → 人工恢復時最後一筆的排序鍵
        self.last_decision: dict[tuple, str] = {}     # (sid, leg, action) → 最近記帳的決定鍵
        self.last_refusal: dict[str, list] = {}       # sid → 最近的拒絕摘要（顯示用）
        self.quotes: dict[str, dict] = {}             # 系統品種 → {bid, ask, changed_at}（易失，不落帳本）
        self.last_equity: float | None = None

    # 帳本事件 → 狀態
    def apply(self, kind: str, sid, data: dict, at: float):
        if kind == "risk_day":
            self.day, self.day_start_equity = data["day"], float(data["equity"])
            if self.daily_locked != self.day:
                self.daily_locked = None
            for b in self.breakers.values():
                b.pop("daily", None)
        elif kind == "risk_peak":
            self.drawdown_ref = float(data["peak"])
            self.lifetime_peak = max(self.lifetime_peak or 0.0, self.drawdown_ref)
        elif kind == "risk_halt":
            self.halted = {"at": at, **data}
        elif kind == "risk_resume":
            if data["scope"] == "account":
                self.halted = None
                if data.get("equity"):
                    self.drawdown_ref = float(data["equity"])
            else:
                self.breakers.get(data["scope"], {}).pop("consecutive", None)
                self.streak_since[data["scope"]] = data.get("since")
        elif kind == "risk_daily_lock":
            self.daily_locked = data["day"]
        elif kind == "closed_baseline":
            self.baseline = set(data["tickets"])
        elif kind == "trade_closed":
            self.trades[int(data["ticket"])] = dict(data)
        elif kind == "breaker_trip":
            self.breakers.setdefault(sid, {})[data["rule"]] = data
        elif kind == "breaker_clear":
            self.breakers.get(sid, {}).pop(data["rule"], None)
        elif kind == "risk_decision":
            self.last_decision[tuple(data["key_of"])] = data["key"]
            if not data["decision"]["accepted"]:
                self.last_refusal[sid] = {"at": at, "leg_id": data["key_of"][1], "action": data["key_of"][2],
                                          "reasons": data["decision"]["reasons"]}

    # 快照 → 該記的事件（由網關 _emit 落帳本後才生效）
    def observe(self, book: dict, now: float, cfg, quotes: dict) -> list[tuple]:
        """返回 [(kind, sid, data)]。quotes 已換成系統品種名。"""
        out = []
        for sym, q in quotes.items():
            old = self.quotes.get(sym)
            if old is None:                             # 首見（網關啟動後）：視為此刻有效，之後不跳才算陳舊
                self.quotes[sym] = {"bid": q["bid"], "ask": q["ask"], "changed_at": now}
            elif (old["bid"], old["ask"]) != (q["bid"], q["ask"]):
                self.quotes[sym] = {"bid": q["bid"], "ask": q["ask"], "changed_at": now}
        try:
            equity = float(book["funds"]["equity"])
        except (KeyError, TypeError, ValueError):
            return out
        if not math.isfinite(equity) or equity <= 0:
            return out
        self.last_equity = equity
        c = self.cfg
        day = utc_day(now)
        state_day, day_start = self.day, self.day_start_equity
        if state_day != day:
            out.append(("risk_day", None, {"day": day, "equity": equity}))
            for sid, b in sorted(self.breakers.items()):
                if "daily" in b:
                    out.append(("breaker_clear", sid, {"rule": "daily", "why": "新的 UTC 日自動解除"}))
            state_day, day_start = day, equity
        ref = self.drawdown_ref
        if ref is None or equity > ref * (1 + PEAK_STEP):
            out.append(("risk_peak", None, {"peak": equity, "previous": ref}))
            ref = equity
        if self.halted is None and equity <= ref * (1 - c.max_drawdown_pct / 100.0):
            out.append(("risk_halt", None, {"reason": "max_drawdown", "equity": equity, "ref": ref,
                                            "drawdown_pct": round((1 - equity / ref) * 100, 4)}))
        locked = self.daily_locked == state_day
        if not locked and equity <= day_start * (1 - c.daily_loss_pct / 100.0):
            out.append(("risk_daily_lock", None, {"day": state_day, "equity": equity, "day_start": day_start,
                                                  "loss_pct": round((1 - equity / day_start) * 100, 4)}))
        # 已平倉交易 → 單策略熔斷
        by_magic = {s.magic: s.strategy_id for s in cfg.strategies.values()}
        closed = [h for h in book.get("closed") or [] if h["type"] in (0, 1)]
        if self.baseline is None:
            out.append(("closed_baseline", None, {"tickets": sorted(h["ticket"] for h in closed)}))
            baseline = {h["ticket"] for h in closed}
        else:
            baseline = self.baseline
        offset = round((book["times"]["server"] - book["times"]["gmt"]) / 1800.0) * 1800
        new = {}
        inv = {v: k for k, v in cfg.symbol_map.items()}
        for h in closed:
            t = h["ticket"]
            sid = by_magic.get(h["magic"])
            if sid is None or t in baseline or t in self.trades:
                continue
            sym = inv.get(h["sym"], h["sym"])
            vpu, why = value_per_unit(sym, cfg.symbol_specs.get(sym), book["account"]["currency"], quotes)
            side = 1 if h["type"] == 0 else -1
            pnl = None if vpu is None else round((h["close_price"] - h["open_price"]) * side * h["lots"] * vpu, 6)
            close_utc = int(h["close_time"] - offset)
            rec = {"ticket": t, "strategy": sid, "sym": sym, "side": "long" if side > 0 else "short",
                   "lots": h["lots"], "open_price": h["open_price"], "close_price": h["close_price"],
                   "close_time": h["close_time"], "offset_s": offset, "close_utc": close_utc,
                   "day": utc_day(close_utc), "comment": h["comment"], "pnl": pnl, "pnl_note": why}
            new[t] = rec
            out.append(("trade_closed", sid, rec))
        trades = {**self.trades, **new}
        for s in cfg.strategies.values():
            sid = s.strategy_id
            have = dict(self.breakers.get(sid, {}))
            if self.day != state_day:
                have.pop("daily", None)                 # 換日：昨天的日虧熔斷已隨 risk_day 解除
            mine = [r for r in trades.values() if r["strategy"] == sid]
            day_pnl = sum(r["pnl"] or 0.0 for r in mine if r["day"] == state_day)
            if "daily" not in have and day_pnl < 0 and -day_pnl >= day_start * c.breaker_daily_loss_pct / 100.0:
                out.append(("breaker_trip", sid, {"rule": "daily", "day": state_day, "realized": round(day_pnl, 6),
                                                  "day_start_equity": day_start}))
            streak, last_key = consecutive_losses(mine, self.streak_since.get(sid))
            if "consecutive" not in have and streak >= c.breaker_consecutive_losses:
                out.append(("breaker_trip", sid, {"rule": "consecutive", "losses": streak, "last": last_key}))
        return out

    def breaker_reason(self, sid) -> str | None:
        b = self.breakers.get(sid) or {}
        if "consecutive" in b:
            return "breaker_consecutive"
        if "daily" in b:
            return "breaker_daily"
        return None

    def quote_recv_ns(self, sym) -> int | None:
        q = self.quotes.get(sym)
        if q is None or q["changed_at"] is None:
            return None
        return int(round(q["changed_at"] * 1e9))


def _key(r):
    return [int(r["close_utc"]), int(r["ticket"])]


def consecutive_losses(segments: list[dict], since=None) -> tuple[int, list | None]:
    """把部分平倉段（註釋 to #N）併回同一筆交易；從最近一筆往回數連續虧損（pnl < 0）。
    since：人工恢復時的排序鍵，之前的交易不計。返回 (連虧筆數, 最後一筆的排序鍵)。"""
    segs = sorted(segments, key=_key)
    carry, trades = {}, []
    for s in segs:
        acc = carry.pop(int(s["ticket"]), 0.0) + (s["pnl"] or 0.0)
        c = str(s.get("comment") or "")
        if c.startswith("to #"):
            try:
                carry[int(c[4:].split()[0].strip("[]"))] = acc
                continue
            except ValueError:
                pass
        trades.append((_key(s), acc))
    if since is not None:
        trades = [t for t in trades if t[0] > list(since)]
    n = 0
    for _, pnl in reversed(trades):
        if pnl < 0:
            n += 1
        else:
            break
    return n, (trades[-1][0] if trades else None)


# ── 重算 ───────────────────────────────────────────────
def replay_decisions(journal_path: Path) -> dict:
    """唯讀打開網關帳本，逐筆用記下的輸入重算風控決定，與當時記下的結果比對。"""
    uri = f"file:{Path(journal_path)}?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        rows = db.execute("SELECT id, strategy, data FROM events WHERE kind='risk_decision' ORDER BY id").fetchall()
    finally:
        db.close()
    n, mismatches, refused = 0, [], 0
    for i, sid, raw in rows:
        d = json.loads(raw)
        n += 1
        got = evaluate(d["inputs"])
        want = d["decision"]
        if not want["accepted"]:
            refused += 1
        if (got["accepted"], got["reasons"], got["lots"], got["risk"]) != \
                (want["accepted"], want["reasons"], want["lots"], want["risk"]):
            mismatches.append({"id": i, "strategy": sid, "recorded": want, "recomputed": got})
    return {"decisions": n, "refused": refused, "mismatches": mismatches, "ok": not mismatches}
