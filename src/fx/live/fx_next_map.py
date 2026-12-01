"""fx-next 原引擎在 T 時刻的持倉／掛單 → 目標持倉單（engine "fx_next"；格式見 target_book.py）。

輸入是長駐工作端 ``fx_next_live_worker.py`` 的 evaluate 結果（引擎由上線交易日重跑到 T，數據結尾仍持有的部位
由引擎剔除、經觀察掛鉤取回原物件）。對應規則（任何一條不能確定 ⟹ 整份 invalid 並寫明原因，不猜、不寫「全平」）：

- 部位：每個數據結尾仍持有的部位一個 leg（多筆同時持倉各自一個）；金字塔加倉腿（未平的）各自一個 leg。
  leg_id 用上游自己的意圖編號（入場分鐘＋方向＋持倉編號），加倉腿＝主倉 leg_id + ".p<腿的持倉編號>"：
  同一筆在每一輪重跑都得到同一個編號。**掛單成交的主倉**（stop_order／limit_order 整日掛單、bar_stop_order／
  bar_limit_order K 線掛單）改用「落單時刻＋方向＋o」（整日掛單＝入場窗口開始；K 線掛單＝訊號 K 線收市），掛單
  當下就定得出，成交前後是同一個 leg（網關看到的是同一 leg 由掛單變持倉）。
- 入場早於上線時刻的部位（上線分鐘所屬交易日內、上線之前成交）照上游影子盤「不入帳」口徑不列入目標。
- side：上游 long/short 原樣；其他值 ⟹ invalid。
- 手數：上游引擎以 R 計、不定手數 ⟹ lots=None；risk_basis 帶倉位倍數（加倉腿＝pyramid.size）、餘下比例、
  入場止損距離、當前止損距離（點），P4 的風控據此算手數。頂層 risk_basis.sizing＝{risk, 登記的 risk_pct}。
- stop：引擎當下的止蝕價（含保本、移動止蝕之後的值）。規則「不設止蝕」或「收市確認止蝕」（盤中觸及不出場）
  ⟹ 券商止損單表達不了 ⟹ invalid。
- target：沒有分批時同前——未完成的止盈只剩一個、且一次平掉全部餘倉 ⟹ 該觸發價；沒有 ⟹ None；多個全平止盈
  並存 ⟹ invalid。凍結時沒算出的目標（觸發價 None）引擎永不觸發，略過。

分批止盈（實盤並軌：一張券商票只有一個止盈價，分批要在券商端觸發，不能等下一根判定 K 線）：
- 規則裡比例小於 1 的止盈（partial，或帶 fraction<1 的目標）各成一段：leg_id = 主 leg_id + ":x<出場索引>"，
  比例＝該條 fraction（佔初始倉）；餘下的一段 leg_id = 主 leg_id + ":r"，比例＝1 − Σ分批比例，止盈＝全平止盈（沒有
  ⟹ None）。各段的止盈取「自己的觸發價」與「全平止盈」中較近的一個（引擎在全平止盈處平掉全部餘倉）。
- 每段 risk_basis.tranche = {group: 主 leg_id, fraction, index}，remaining_fraction = 1（每段只會整段平）；
  止損全組共用（移動、保本、分批後才啟動的移動止蝕都同時套到每一段）。已完成的分批不再列出。
- 分批比例合計超過 1、或引擎的餘倉比例與「未完成的分批＋餘段」對不上 ⟹ invalid。

掛單（成交前的入場、觸價成交的加倉）：
- 引擎在成交那一分鐘才按成交價算止損與止盈。工作端按引擎同一算法回答「若在掛單價成交，止損、各止盈離成交價
  多遠」：只有距離在掛單當下已確定的才表達——止蝕 fixed_distance／percent（按掛單價算）／atr_multiple
  （ATR 週期須與判定週期對齊：到下一根判定 K 線前 ATR 不會變），止盈 target_r／partial（以止損距離計）／
  target_distance／target_atr（同上對齊）。結構類止蝕或 target_level ⟹ invalid（寫明原因）。
- 掛單 leg：stop = 掛單價 ∓ 止損距離、target = 掛單價 ± 止盈距離，risk_basis.anchor = {stop_distance,
  target_distance}（價格距離）＝「止損止盈相對成交價」：網關見到券商的實際成交價後，按同一距離重錨（風險距離不變）。
  成交後的部位只要止損還沒被移動，也帶同一個 anchor（止損移動後改用引擎的絕對價）。
- 整日掛單（stop_order／limit_order，rearm never）：當日入場窗口內、沒有持倉、當日還沒入場 ⟹ 各方向一張；
  expiry.expire_at＝窗口結束；oco（預設）⟹ risk_basis.oco = true（一張成交，網關撤其他 oco 掛單）。
  附加條件、撤單條件、組件引用、新聞窗口、連虧暫停、入場冷卻、多筆同時持倉、定頻閘門、其他 rearm ⟹ invalid。
- K 線掛單（bar_stop_order／bar_limit_order）：引擎的未成交掛單各一張，到期＝引擎的 cancel_from；有持倉或當日
  入場數已滿時引擎不成交 ⟹ 不列。
- 引擎會在成交時拒絕的（ATR 未形成、止損距離低於下限、盈虧比不足、超過加倉風險上限）⟹ 不列這張掛單。
- 金字塔加倉 fill: stop_order：餘下各次加倉各一張買入／賣出停損（leg_id = 主倉 + ".p<腿編號>"，成交後同一 leg），
  risk_basis.parent = 主倉 leg_id、size_factor = pyramid.size；stop_mode unified 時止損取「自己的」與「全組最有利」
  之中較有利者（取到全組止損 ⟹ 絕對價，不帶止損 anchor）。ref: last_entry 的後續各次假設前一次剛好在掛單價成交
  （跳空成交 ⟹ 下一份目標改價）。加倉已觸發、下一分鐘開市成交（next_open）⟹ 一個 state=entering 的部位。
- 執行期缺口（engine_gap）⟹ invalid。
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation

import pandas as pd

from .target_book import SCHEMA, SCHEMA_VERSION, intent_sha256, iso_utc, validate

FILL_RELATIVE = ("partial", "target_r", "target_distance", "target_atr")
ANCHORED_ORIGINS = ("level", "bar", "pyramid_stop_order")
TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
EPS = Decimal("1e-9")


class Unmappable(Exception):
    pass


def minute_iso(minute: int) -> str:
    return pd.Timestamp(int(minute) * 60, unit="s", tz="UTC").isoformat()


def leg_id(entry_min: int, side: str, seq: int) -> str:
    stamp = pd.Timestamp(int(entry_min) * 60, unit="s", tz="UTC").strftime("%Y%m%dT%H%MZ")
    return f"{stamp}-{'L' if side == 'long' else 'S'}-{int(seq)}"


def order_leg_id(basis_min: int, side: str) -> str:
    """掛單成交的主倉：落單時刻＋方向＋o（掛單當下就定得出，成交後不變）。"""
    stamp = pd.Timestamp(int(basis_min) * 60, unit="s", tz="UTC").strftime("%Y%m%dT%H%MZ")
    return f"{stamp}-{'L' if side == 'long' else 'S'}-o"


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


# ── 分批 ───────────────────────────────────────────────
def _is_tranche(t: dict) -> bool:
    return t["kind"] == "partial" or _dec(t["fraction"], "止盈比例") < 1


def _nearer(side: str, a, b):
    vals = [v for v in (a, b) if v is not None]
    if not vals:
        return None
    return min(vals) if side == "long" else max(vals)


def _split(side: str, specs: list[dict], live: dict, done: set, remaining: Decimal | None, where: str):
    """分批計劃。specs：規則裡全部止盈 [{kind, index, fraction}]；live：未完成且有值的 {index: 價或距離}。
    返回 None（沒有分批，走單一止盈）或 [(後綴, 比例, 止盈值 | None, 止盈來源 kind | None, index | None)]。"""
    tranche = [t for t in specs if _is_tranche(t)]
    if not tranche:
        return None
    total = sum((_dec(t["fraction"], "分批比例") for t in tranche), Decimal(0))
    if total > 1 + EPS:
        raise Unmappable(f"{where} 分批止盈比例合計 {total} 超過 1")
    rest = Decimal(1) - total
    full = [t for t in specs if not _is_tranche(t) and t["index"] not in done and live.get(t["index"]) is not None]
    if len(full) > 1:
        raise Unmappable(f"{where} 同時有 {len(full)} 個全平止盈，單一止盈價表達不了")
    full_v = live[full[0]["index"]] if full else None
    full_k = full[0]["kind"] if full else None
    open_t = [t for t in tranche if t["index"] not in done]
    if remaining is not None:
        expect = rest + sum((_dec(t["fraction"], "分批比例") for t in open_t), Decimal(0))
        if abs(remaining - expect) > EPS:
            raise Unmappable(f"{where} 引擎餘倉 {remaining} 與未完成分批＋餘段 {expect} 對不上")
    out = []
    for t in open_t:
        own = live.get(t["index"])
        v = _nearer(side, own, full_v)
        src = t["kind"] if v is not None and v == own else full_k
        out.append((f":x{int(t['index'])}", float(_dec(t["fraction"], "分批比例")), v, src, int(t["index"])))
    if rest > EPS:
        out.append((":r", float(rest), full_v, full_k, None))
    return out


# ── 部位 ───────────────────────────────────────────────
def _leg(pos: dict, lid: str, symbol: str, pip: float, where: str, *, parent: str | None = None) -> list[dict]:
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
    base = {
        "leg_id": lid, "symbol": symbol, "side": side, "state": "open", "lots": None,
        "stop": stop, "target": None,
        "entry_time": minute_iso(pos["entry_min"]), "entry_price": entry,
        "risk_basis": {"size_factor": size, "entry_lots": None, "remaining_fraction": round(remaining, 10),
                       "entry_stop_distance_pips": round(abs(entry - initial) / pip, 6) or None,
                       "stop_distance_pips": round((entry - stop) * d / pip, 6)},
    }
    anchored = ((pos.get("origin") or {}).get("kind") in ANCHORED_ORIGINS)
    stop_anchor = abs(entry - initial) if anchored and _dec(pos["stop"], "止蝕價") == _dec(pos["initial_stop"], "止蝕價") \
        else None
    if parent is not None:
        base["risk_basis"]["parent"] = parent
    specs = pos.get("exit_targets")
    live = {int(t["index"]): _float(t["trigger"], f"{where} 止盈價")
            for t in pos.get("targets") or [] if t.get("trigger") is not None}
    plan = None if specs is None else _split(side, specs, live, set(pos.get("done") or []),
                                             _dec(pos["remaining"], f"{where} 餘下比例"), where)
    if plan is None:
        target = _target(pos, where)
        base["target"] = target
        kind = next((t["kind"] for t in pos.get("targets") or [] if t.get("trigger") is not None), None)
        anchor = _anchor(stop_anchor, abs(target - entry) if (anchored and target is not None
                                                                and kind in FILL_RELATIVE) else None)
        if anchor:
            base["risk_basis"]["anchor"] = anchor
        return [base]
    out = []
    for suffix, frac, tp, src, index in plan:
        leg = {**base, "leg_id": lid + suffix, "target": tp,
               "risk_basis": {**base["risk_basis"], "remaining_fraction": 1.0,
                              "tranche": {"group": lid, "fraction": round(frac, 10), "index": index}}}
        anchor = _anchor(stop_anchor, abs(tp - entry) if (anchored and tp is not None and src in FILL_RELATIVE)
                         else None)
        if anchor:
            leg["risk_basis"]["anchor"] = anchor
        out.append(leg)
    return out


def _anchor(stop_d, target_d):
    if stop_d is None and target_d is None:
        return None
    return {"stop_distance": None if stop_d is None else round(float(stop_d), 10),
            "target_distance": None if target_d is None else round(float(target_d), 10)}


# ── 掛單 ───────────────────────────────────────────────
def aligned(atr_tf: str, decision_tf: str) -> bool:
    """ATR 週期的 K 線收盤都落在判定週期的收盤上 ⟹ 兩根判定 K 線之間 ATR 不變。"""
    if atr_tf not in TF_MINUTES or decision_tf not in TF_MINUTES:
        return False
    if decision_tf == "D1":
        return atr_tf == "D1"
    if atr_tf == "D1":
        return TF_MINUTES[decision_tf] <= 60              # 紐約 17:00 = UTC 整點
    return TF_MINUTES[atr_tf] % TF_MINUTES[decision_tf] == 0


def _fill_plan(plan, where: str, decision_tf: str):
    if not isinstance(plan, dict):
        raise Unmappable(f"{where}：工作端沒有給出成交計劃")
    if "unsupported" in plan:
        raise Unmappable(f"{where}：{plan['unsupported']}，掛單當下無法確定止損止盈")
    if "skip" in plan:
        return None
    for tf in plan.get("atr_timeframes") or []:
        if not aligned(tf, decision_tf):
            raise Unmappable(f"{where}：ATR 週期 {tf} 與判定週期 {decision_tf} 不對齊（成交前 ATR 可能改變）")
    return plan


def _pending_legs(base_id, side, otype, price, plan, *, symbol, pip, where, expire_at, size=1.0, parent=None,
                  oco=None, active_from=None, stop_override=None) -> list[dict]:
    d = 1 if side == "long" else -1
    sd = _float(plan["stop_distance"], f"{where} 止損距離")
    own_stop = price - d * sd
    stop = own_stop if stop_override is None else stop_override
    targets = [{"kind": t["kind"], "index": int(t["index"]), "fraction": t["fraction"]} for t in plan["targets"]]
    live = {int(t["index"]): _float(t["distance"], f"{where} 止盈距離") for t in plan["targets"]}
    split = _split(side, targets, {k: price + d * v for k, v in live.items()}, set(), None, where)
    if split is None:
        if len(live) > 1:
            raise Unmappable(f"{where} 同時有 {len(live)} 個全平止盈，單一止盈價表達不了")
        tp = next(iter(live.values()), None)
        split = [("", None, None if tp is None else price + d * tp, None, None)]
    out = []
    for suffix, frac, tp, _src, index in split:
        rb = {"size_factor": float(size), "stop_distance_pips": round(abs(price - stop) / pip, 6)}
        anchor = _anchor(sd if stop_override is None else None, None if tp is None else abs(tp - price))
        if anchor:
            rb["anchor"] = anchor
        if frac is not None:
            rb["tranche"] = {"group": base_id, "fraction": round(frac, 10), "index": index}
        if parent is not None:
            rb["parent"] = parent
        if oco is not None:
            rb["oco"] = bool(oco)
        if active_from is not None:
            rb["active_from"] = active_from
        out.append({"leg_id": base_id + suffix, "symbol": symbol, "side": side, "type": otype,
                    "price": float(price), "lots": None, "stop": float(stop), "target": tp,
                    "expiry": {"expire_at": expire_at, "bars_left": None}, "order_ref": None, "risk_basis": rb})
    return out


def _entering_leg(base_id, side, est, plan, *, symbol, size, parent, where) -> dict:
    d = 1 if side == "long" else -1
    sd = _float(plan["stop_distance"], f"{where} 止損距離")
    live = [_float(t["distance"], f"{where} 止盈距離") for t in plan["targets"]]
    if any(_is_tranche(t) for t in plan["targets"]):
        raise Unmappable(f"{where} 開市成交的加倉帶分批止盈，表達不了")
    if len(live) > 1:
        raise Unmappable(f"{where} 同時有 {len(live)} 個全平止盈，單一止盈價表達不了")
    td = live[0] if live else None
    return {"leg_id": base_id, "symbol": symbol, "side": side, "state": "entering", "lots": None,
            "stop": est - d * sd, "target": None if td is None else est + d * td, "entry_time": None,
            "entry_price": None,
            "risk_basis": {"size_factor": float(size), "entry_lots": None, "remaining_fraction": 1.0,
                           "entry_stop_distance_pips": None, "stop_distance_pips": None,
                           "anchor": _anchor(sd, td), "parent": parent}}


def _pyramid_pending(pos, main, symbol, pip, where, decision_tf):
    positions, pending = [], []
    side = pos["side"]
    d = 1 if side == "long" else -1
    for item in pos.get("pyramid_next") or []:
        w = f"{where} 第 {item['seq']} 腿加倉"
        plan = _fill_plan(item["fill"], w, decision_tf)
        if plan is None:
            break                                         # 引擎不會加這一次：之後的次序都不成立
        lid = f"{main}.p{int(item['seq'])}"
        size = _float(item["size"], f"{w} 倉位倍數")
        if item["mode"] == "next_open":
            positions.append(_entering_leg(lid, side, _float(item["est_price"], f"{w} 估價"), plan, symbol=symbol,
                                           size=size, parent=main, where=w))
            continue
        price = _float(item["price"], f"{w} 掛單價")
        override = None
        if item.get("stop_mode") == "unified":
            own = price - d * _float(plan["stop_distance"], f"{w} 止損距離")
            best = _float(item["best_stop"], f"{w} 全組止損")
            if (best > own) if side == "long" else (best < own):
                override = best
        expire = None if item.get("expire_min") is None else minute_iso(item["expire_min"])
        pending += _pending_legs(lid, side, "stop", price, plan, symbol=symbol, pip=pip, where=w, expire_at=expire,
                                 size=size, parent=main, stop_override=override)
    return positions, pending


def map_positions(evaluation: dict, *, symbol: str, pip: float, go_live_min: int, decision_tf: str = "H1"):
    """(positions, pending, 被略過的上線前部位數)；不能確定 ⟹ Unmappable。"""
    if evaluation.get("engine_gap"):
        raise Unmappable(f"引擎執行期缺口：{sorted((evaluation.get('expr_errors') or {}))}")
    if evaluation.get("plan_error"):
        raise Unmappable(f"讀取掛單／加倉狀態失敗：{evaluation['plan_error']}")
    if evaluation.get("entry_orders_unmappable"):
        raise Unmappable(evaluation["entry_orders_unmappable"])
    if "entry_orders" not in evaluation and evaluation.get("pending"):
        raise Unmappable(f"有 {len(evaluation['pending'])} 張未成交掛單；工作端沒有給出成交計劃（版本過舊）")
    positions = sorted(evaluation.get("positions") or [], key=lambda p: (int(p["entry_min"]), int(p.get("seq", 1))))
    if (positions or evaluation.get("entry_orders")) and evaluation.get("stop_close_confirm"):
        raise Unmappable("規則用收市確認止蝕（盤中觸及不出場），券商止損單表達不了")
    out, pending, skipped = [], [], 0
    for n, pos in enumerate(positions):
        where = f"部位 {n + 1}"
        if int(pos["entry_min"]) < int(go_live_min):
            skipped += 1                         # 上游口徑：入場早於上線時刻，平倉後也不入帳
            continue
        if pos.get("pyramid_add_pending") and "pyramid_next" not in pos and "origin" not in pos:
            raise Unmappable(f"{where} 加倉已觸發但未成交，工作端沒有給出成交計劃（版本過舊）")
        origin = pos.get("origin") or {}
        if origin.get("kind") in ("level", "bar"):
            main = order_leg_id(origin["basis_min"], pos.get("side"))
        else:
            main = leg_id(pos["entry_min"], pos.get("side"), pos.get("seq", 1))
        out += _leg(pos, main, symbol, pip, where)
        for leg in pos.get("legs") or []:
            if leg.get("side") != pos.get("side"):
                raise Unmappable(f"{where} 的加倉腿方向與主倉不同")
            out += _leg(leg, f"{main}.p{int(leg.get('seq', 0))}", symbol, pip, f"{where} 加倉腿 {leg.get('seq')}",
                        parent=main)
        p_pos, p_pend = _pyramid_pending(pos, main, symbol, pip, where, decision_tf)
        out += p_pos
        pending += p_pend
    through = evaluation.get("through")
    for k, order in enumerate(evaluation.get("entry_orders") or []):
        side = order.get("side")
        if side not in ("long", "short"):
            raise Unmappable(f"掛單 {k + 1} 方向 {side!r} 不是 long/short")
        where = f"{'買入' if side == 'long' else '賣出'}掛單 {k + 1}"
        plan = _fill_plan(order.get("fill"), where, decision_tf)
        if plan is None:
            continue                             # 引擎在成交時會拒絕：不掛
        if order.get("type") not in ("stop", "limit"):
            raise Unmappable(f"{where} 類型 {order.get('type')!r} 不是 stop/limit")
        act = int(order["active_from"])
        pending += _pending_legs(order_leg_id(order["basis_min"], side), side, order["type"],
                                 _float(order["price"], f"{where} 價"), plan, symbol=symbol, pip=pip, where=where,
                                 expire_at=minute_iso(order["cancel_from"]), oco=bool(order.get("oco", True)),
                                 active_from=minute_iso(act) if through is not None and act > int(through) + 1
                                 else None)
    ids = [leg["leg_id"] for leg in out + pending]
    if len(ids) != len(set(ids)):
        raise Unmappable("上游持倉編號重複，leg_id 無法唯一")
    return out, pending, skipped


def build_book(evaluation: dict | None, *, spec, symbol_spec: dict, seq: int, as_of_bar, valid_until, recorded_at,
               engine_version: str, fingerprint: dict | None, invalid_reason: str | None = None):
    """組一份已校驗的目標持倉單。回傳 (book, 被略過的上線前部位數)。"""
    pip = float(symbol_spec["pip_size"])
    skipped = 0
    if invalid_reason is not None:
        positions, pending, status, reason = None, None, "invalid", invalid_reason
    else:
        try:
            positions, pending, skipped = map_positions(evaluation, symbol=spec.symbol, pip=pip,
                                                        go_live_min=int(spec.go_live.timestamp() // 60),
                                                        decision_tf=spec.timeframe)
            status, reason = "ok", None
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
    if status == "ok":
        try:
            validate(book)
        except Exception as exc:                 # 映射出了目標單收不下的值：記一份 invalid（寫明原因），不卡住重試
            book.update(status="invalid", invalid_reason=f"目標持倉單校驗不合格：{type(exc).__name__}: {exc}"[:2000],
                        positions=None, pending=None)
            book["intent_sha256"] = intent_sha256(book)
    validate(book)
    return book, skipped
