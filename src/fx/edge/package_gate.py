"""策略包的目標單閘門：把交接三條套到 ``target_book.derive_native`` 推導出的目標持倉單上（設計 §12.4）。

交接落在目標持倉的推導上，不動影子帳本。每條的閘門狀態見 ``package.entry_state``：
- active（新增與保留）：只認**決策時刻 ≥ active_since** 的持倉與掛單（active_since = 該條最初生效的時刻；
  保留到下一版時沿用，所以生效前留下、到現在還沒出場的舊倉繼續不跟）；
- retiring（移除）：退役生效（目標的判定根 as_of_bar ≥ retire_at）後，只留「active_since ≤ 決策時刻、且
  **成交時刻 < retire_at**」的持倉，待入場的部位與所有掛單一律去掉；一個持倉都不剩 ⟹ done。
  退役尚未生效（as_of_bar < retire_at）⟹ 照 active 規則（舊包仍管著它）。

時刻從哪裡來：目標單裡的持倉只有成交時刻（entry_time），掛單沒有任何時刻欄位；而且目標格式不能加欄位
（會改掉每份目標的意圖雜湊，總台與工作站逐份對不上）。所以閘門另收同一份影子快照
（``ForwardExecution.snapshot()``，derive_native 的輸入），按 leg 對回去取時刻：
- 已持有的部位 ``t<n>`` ↔ 快照 position（trade_id = n）：決策時刻 = position.signal_time，成交 = entry_time；
  由掛單成交的部位，引擎把掛單的 signal_time 帶到部位上，所以決策時刻就是當初下掛單的判定根；
- 待入場的部位（state=entering）↔ 快照 pending（kind=open）：決策時刻 = 目標的 as_of_bar，未成交；
- 生效中的掛單（order_ref = k）↔ 快照 order（order_id = k）：決策時刻 = order.signal_time；
- 待生效的掛單（order_ref = null）↔ 快照 pending（PlaceOrder）：決策時刻 = as_of_bar。

為什麼新增條目比「決策時刻」而不是「成交時刻」：生效前下的掛單已被閘門去掉（真倉沒有掛），若它在生效後
成交，比成交時刻會讓這筆倉突然出現在目標裡、真倉以市價追進；比決策時刻則前後一致地不跟。
退役比「成交時刻」：退役生效時掛單已全撤，之後才成交的倉對真倉是新倉，不認。

過濾後重算 intent_sha256 並跑 target_book.validate（目標格式不變，網關照常讀）。
"""
from __future__ import annotations

import copy
import json

import pandas as pd

from ..backtest.ledger import _jsonable
from ..live.target_book import ORDER_TYPES, derive_native, intent_sha256, validate
from .package import PackageError, validate_entry_state

__all__ = ["gate_book", "derive_gated"]


def _ts(value) -> pd.Timestamp:
    t = pd.Timestamp(value)
    if t.tzinfo is None:
        raise PackageError(f"時刻必須帶時區：{value!r}")
    return t.tz_convert("UTC")


def _leg_times(book: dict, snap: dict) -> dict:
    """leg_id → (決策時刻, 成交時刻或 None)。對不上快照 ⟹ PackageError（目標與快照不是同一份）。"""
    as_of = _ts(book["as_of_bar"])
    pos, order, pend = snap.get("position"), snap.get("order"), snap.get("pending")
    out = {}
    for leg in book["positions"]:
        lid = leg["leg_id"]
        if leg["state"] == "open":
            if pos is None or f"t{int(pos['trade_id'])}" != lid:
                raise PackageError(f"目標的持倉 {lid} 在快照裡找不到對應部位")
            out[lid] = (_ts(pos["signal_time"]), _ts(pos["entry_time"]))
        else:                                                   # entering：待成交的市價開倉
            if pend is None or pend.get("kind") != "open" or _ts(pend["signal_time"]) != as_of:
                raise PackageError(f"目標的待入場部位 {lid} 在快照裡找不到對應的開倉指令")
            out[lid] = (as_of, None)
    for leg in book["pending"]:
        lid, ref = leg["leg_id"], leg["order_ref"]
        if ref is not None:
            if order is None or int(order["order_id"]) != ref:
                raise PackageError(f"目標的掛單 {lid}（order_ref={ref}）在快照裡找不到")
            out[lid] = (_ts(order["signal_time"]), None)
        else:
            if pend is None or pend.get("kind") not in ORDER_TYPES or _ts(pend["signal_time"]) != as_of:
                raise PackageError(f"目標的待生效掛單 {lid} 在快照裡找不到對應的下單指令")
            out[lid] = (as_of, None)
    return out


def gate_book(book: dict, entry_state: dict, *, snapshot: dict) -> dict:
    """對一份 derive_native 的目標套用交接規則。

    book：``derive_native`` 的結果（我方引擎，已校驗）；
    entry_state：``package.entry_state(...)``；
    snapshot：推導這份目標用的同一份影子快照（dict 或其 JSON 形式）。

    回 ``{"book": 過濾後的目標（已重算 intent_sha256、通過 validate）, "done": bool, "effective": bool,
    "dropped": [{"leg_id", "reason"}...]}``：
    - effective：這份目標的判定根是否已到該條的生效時刻（active：as_of_bar ≥ active_since；retiring：
      as_of_bar ≥ retire_at）；
    - done：退役已生效且一個持倉都不剩（包管理器據此記 retired_done、之後不再推導）。
    status=invalid 的目標原樣回傳（positions/pending 為 null，網關本來就不動它），done=False。
    """
    validate(book)
    state = validate_entry_state(entry_state)
    if book["engine"] != "native":
        raise PackageError("策略包只管我方引擎的目標單（engine=native）")
    out = copy.deepcopy(book)
    as_of = _ts(book["as_of_bar"])
    since = _ts(state["active_since"])
    retire_at = None if state["retire_at"] is None else _ts(state["retire_at"])
    retiring = state["role"] == "retiring" and as_of >= retire_at
    effective = as_of >= (retire_at if state["role"] == "retiring" else since)
    if book["status"] != "ok":
        return {"book": out, "done": False, "effective": effective, "dropped": []}
    snap = json.loads(json.dumps(_jsonable(snapshot), allow_nan=False))
    if int(snap.get("n_closed", -1)) != book["shadow"]["n_closed"]:
        raise PackageError("快照的已平倉筆數與目標不同（不是推導這份目標的那份快照）")
    times = _leg_times(book, snap)
    dropped = []

    def keep_position(leg) -> bool:
        decided, filled = times[leg["leg_id"]]
        if decided < since:
            dropped.append({"leg_id": leg["leg_id"], "reason": "生效前的決策"})
            return False
        if retiring and (filled is None or filled >= retire_at):
            dropped.append({"leg_id": leg["leg_id"], "reason": "退役後的新倉"})
            return False
        return True

    def keep_pending(leg) -> bool:
        if retiring:
            dropped.append({"leg_id": leg["leg_id"], "reason": "退役中不掛單"})
            return False
        if times[leg["leg_id"]][0] < since:
            dropped.append({"leg_id": leg["leg_id"], "reason": "生效前的掛單"})
            return False
        return True

    out["positions"] = [leg for leg in out["positions"] if keep_position(leg)]
    out["pending"] = [leg for leg in out["pending"] if keep_pending(leg)]
    out["intent_sha256"] = intent_sha256(out)
    validate(out)
    return {"book": out, "done": retiring and not out["positions"], "effective": effective, "dropped": dropped}


def derive_gated(snapshot: dict, config: dict, entry_state: dict, **derive_kwargs) -> dict:
    """``derive_native`` + ``gate_book`` 一步做完（工作站記目標、總台重算核對都用這個）。

    derive_kwargs：seq、as_of_bar、valid_until、recorded_at、shadow_as_of（同 derive_native）。
    """
    book = derive_native(snapshot, config, **derive_kwargs)
    return gate_book(book, entry_state, snapshot=snapshot)
