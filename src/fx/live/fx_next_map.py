"""fx-next 原引擎在 T 時刻的持倉／掛單 → 目標持倉單（engine "fx_next"；格式見 target_book.py）。

輸入是長駐工作端 ``fx_next_live_worker.py`` 的 evaluate 結果（引擎由上線交易日重跑到 T，數據結尾仍持有的部位
由引擎剔除、經觀察掛鉤取回原物件）。對應規則（任何一條不能確定 ⟹ 整份 invalid 並寫明原因，不猜、不寫「全平」）：

- 部位：每個數據結尾仍持有的部位一個 leg（多筆同時持倉各自一個）；金字塔加倉腿（未平的）各自一個 leg。
  leg_id 用上游自己的意圖編號（入場分鐘＋方向＋持倉編號），加倉腿＝主倉 leg_id + ".p<腿的持倉編號>"：
  同一筆在每一輪重跑都得到同一個編號。
- 入場早於上線時刻的部位（上線分鐘所屬交易日內、上線之前成交）照上游影子盤「不入帳」口徑不列入目標。
- side：上游 long/short 原樣；其他值 ⟹ invalid。
- 手數：上游引擎以 R 計、不定手數 ⟹ lots=None；risk_basis 帶倉位倍數（加倉腿＝pyramid.size）、餘下比例、
  入場止損距離、當前止損距離（點），P4 的風控據此算手數。頂層 risk_basis.sizing＝{risk, 登記的 risk_pct}。
- stop：引擎當下的止蝕價（含保本、移動止蝕之後的值）。規則「不設止蝕」或「收市確認止蝕」（盤中觸及不出場）
  ⟹ 券商止損單表達不了 ⟹ invalid。
- target：未完成的止盈只剩一個、且一次平掉全部餘倉 ⟹ 該觸發價；沒有 ⟹ None；分批止盈（比例小於餘倉）或
  多個全平止盈並存 ⟹ 單一止盈價表達不了 ⟹ invalid。凍結時沒算出的目標（觸發價 None）引擎永不觸發，略過。
- 掛單（bar_stop_order / bar_limit_order）：引擎在成交那一分鐘才依成交價計算止損與止盈，掛單當下無法確定
  ⟹ invalid（待 P3/P5 決定表達方式）。加倉已觸發但未成交（同理，止損成交時才算）⟹ invalid。
- 執行期缺口（engine_gap）⟹ invalid。
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation

import pandas as pd

from .target_book import SCHEMA, SCHEMA_VERSION, intent_sha256, iso_utc, validate


class Unmappable(Exception):
    pass


def minute_iso(minute: int) -> str:
    return pd.Timestamp(int(minute) * 60, unit="s", tz="UTC").isoformat()


def leg_id(entry_min: int, side: str, seq: int) -> str:
    stamp = pd.Timestamp(int(entry_min) * 60, unit="s", tz="UTC").strftime("%Y%m%dT%H%MZ")
    return f"{stamp}-{'L' if side == 'long' else 'S'}-{int(seq)}"


def _float(value, what: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise Unmappable(f"{what} 不是數字：{value!r}") from None
    if not math.isfinite(out):
        raise Unmappable(f"{what} 不是有限數：{value!r}")
    return out


def _dec(value, what: str) -> Decimal:
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise Unmappable(f"{what} 不是數字：{value!r}") from None
    if not out.is_finite():
        raise Unmappable(f"{what} 不是有限數")
    return out


def _target(pos: dict, where: str):
    remaining = _dec(pos["remaining"], f"{where} 餘下比例")
    live = [t for t in pos.get("targets") or [] if t.get("trigger") is not None]
    if not live:
        return None
    partial = [t for t in live if t["kind"] == "partial" or _dec(t["fraction"], "止盈比例") < remaining]
    if partial:
        raise Unmappable(f"{where} 有分批止盈（{', '.join(t['kind'] for t in partial)}），單一止盈價表達不了")
    if len(live) > 1:
        raise Unmappable(f"{where} 同時有 {len(live)} 個全平止盈，單一止盈價表達不了")
    return _float(live[0]["trigger"], f"{where} 止盈價")


def _leg(pos: dict, lid: str, symbol: str, pip: float, where: str) -> dict:
    side = pos.get("side")
    if side not in ("long", "short"):
        raise Unmappable(f"{where} 方向 {side!r} 不是 long/short")
    if pos.get("no_stop"):
        raise Unmappable(f"{where} 規則不設止蝕（只有名義 1R），券商止損單表達不了")
    entry = _float(pos["entry_price"], f"{where} 入場價")
    stop = _float(pos["stop"], f"{where} 止蝕價")
    initial = _float(pos["initial_stop"], f"{where} 初始止蝕價")
    remaining = float(_dec(pos["remaining"], f"{where} 餘下比例"))
    if not 0 < remaining <= 1:
        raise Unmappable(f"{where} 餘下比例 {remaining} 不在 (0, 1]")
    size = _float(pos.get("pyr_size", 1.0), f"{where} 倉位倍數")
    if size <= 0:
        raise Unmappable(f"{where} 倉位倍數 {size} 不是正數")
    d = 1 if side == "long" else -1
    return {
        "leg_id": lid, "symbol": symbol, "side": side, "state": "open", "lots": None,
        "stop": stop, "target": _target(pos, where),
        "entry_time": minute_iso(pos["entry_min"]), "entry_price": entry,
        "risk_basis": {"size_factor": size, "entry_lots": None, "remaining_fraction": round(remaining, 10),
                       "entry_stop_distance_pips": round(abs(entry - initial) / pip, 6) or None,
                       "stop_distance_pips": round((entry - stop) * d / pip, 6)},
    }


def map_positions(evaluation: dict, *, symbol: str, pip: float, go_live_min: int):
    """(positions, 被略過的上線前部位數)；不能確定 ⟹ Unmappable。"""
    if evaluation.get("engine_gap"):
        raise Unmappable(f"引擎執行期缺口：{sorted((evaluation.get('expr_errors') or {}))}")
    if evaluation.get("pending"):
        raise Unmappable(f"有 {len(evaluation['pending'])} 張未成交掛單；引擎在成交那一分鐘才依成交價算止損、止盈，"
                         "掛單當下無法確定（目標持倉單 v1 不猜）")
    positions = sorted(evaluation.get("positions") or [], key=lambda p: (int(p["entry_min"]), int(p.get("seq", 1))))
    if positions and evaluation.get("stop_close_confirm"):
        raise Unmappable("規則用收市確認止蝕（盤中觸及不出場），券商止損單表達不了")
    out, skipped = [], 0
    for n, pos in enumerate(positions):
        where = f"部位 {n + 1}"
        if int(pos["entry_min"]) < int(go_live_min):
            skipped += 1                         # 上游口徑：入場早於上線時刻，平倉後也不入帳
            continue
        if pos.get("pyramid_add_pending"):
            raise Unmappable(f"{where} 加倉已觸發但未成交，加倉腿的止損要成交時才算")
        main = leg_id(pos["entry_min"], pos.get("side"), pos.get("seq", 1))
        out.append(_leg(pos, main, symbol, pip, where))
        for leg in pos.get("legs") or []:
            if leg.get("side") != pos.get("side"):
                raise Unmappable(f"{where} 的加倉腿方向與主倉不同")
            out.append(_leg(leg, f"{main}.p{int(leg.get('seq', 0))}", symbol, pip, f"{where} 加倉腿 {leg.get('seq')}"))
    ids = [leg["leg_id"] for leg in out]
    if len(ids) != len(set(ids)):
        raise Unmappable("上游持倉編號重複，leg_id 無法唯一")
    return out, skipped


def build_book(evaluation: dict | None, *, spec, symbol_spec: dict, seq: int, as_of_bar, valid_until, recorded_at,
               engine_version: str, fingerprint: dict | None, invalid_reason: str | None = None):
    """組一份已校驗的目標持倉單。回傳 (book, 被略過的上線前部位數)。"""
    pip = float(symbol_spec["pip_size"])
    skipped = 0
    if invalid_reason is not None:
        positions, pending, status, reason = None, None, "invalid", invalid_reason
    else:
        try:
            positions, skipped = map_positions(evaluation, symbol=spec.symbol, pip=pip,
                                               go_live_min=int(spec.go_live.timestamp() // 60))
            pending, status, reason = [], "ok", None
        except Unmappable as exc:
            positions, pending, status, reason = None, None, "invalid", str(exc)
        except (KeyError, TypeError, ValueError) as exc:
            positions, pending, status, reason = None, None, "invalid", f"引擎結果欄位異常：{type(exc).__name__}: {exc}"
    book = {
        "schema": SCHEMA, "schema_version": SCHEMA_VERSION, "strategy_id": spec.strategy_id,
        "engine": "fx_next", "engine_version": engine_version, "strategy_fingerprint": fingerprint,
        "pipeline": spec.id, "seq": int(seq), "as_of_bar": iso_utc(as_of_bar), "valid_until": iso_utc(valid_until),
        "decision_timeframe": spec.timeframe, "status": status, "invalid_reason": reason,
        "positions": positions, "pending": pending,
        "risk_basis": {"sizing": {"mode": "risk", "lots": None, "risk_pct": float(spec.risk_pct)},
                       "initial_balance": None, "pip_size": pip,
                       "contract_size": float(symbol_spec["contract_size"]),
                       "lot_step": float(symbol_spec["lot_step"]), "min_lot": float(symbol_spec["min_lot"])},
        "shadow": None, "recorded_at": iso_utc(recorded_at),
    }
    book["intent_sha256"] = intent_sha256(book)
    validate(book)
    return book, skipped
