"""紙上對照期的逐筆對照（實盤並軌 P5；設計草案第九節、第十三節第 5、8 項）。

對照兩樣東西，逐筆：
- **lane 這一邊**：由目標持倉單序列重建的交易（每個主倉 leg 一筆；``.p<n>`` 加倉腿計入加倉次數；分批止盈的
  各段 ``:x<n>``／``:r`` 併回主倉一筆，某段消失＝一次分批平倉；掛單不算交易，成交後才算）——信號根＝第一份
  列出它的目標的判定根，止損、止盈每次改動都記下，出場根＝第一份不再列出它的有效目標；出場價取 lane 的已平倉交易
  記錄（trades.jsonl，上游 trades.csv 同欄同字串）。同一個主倉 leg_id 出場後又出現 ⟹ 另一筆（不覆寫前一筆）。
- **基準**：同事提供的記錄（放在 ``data/live_compare/<管道>/reference/``：上游影子帳本 shadow_trades.jsonl 或
  trades.csv），沒有就用同一段數據（lane 實際用過的分鐘）上的 fx-next 離線回測（做法同 P2 逐筆一致）。
- **紙上帳**（網關帳本 paper_fill）：有成交的那一筆，紙上進、出場價與 lane 的進、出場價相差不得超過「成交當時
  記下的點差（報價 ask−bid）＋執行容差」（EXEC_ALLOW_PIPS：目標在引擎成交那分鐘之後才發布、紙上按下一份 EA 快照
  成交，這段延遲的容差，暫定 EURUSD 2 點、XAUUSD 30 點），超過 ⟹「執行偏差」。

執行路徑（第十三節第 5 項之外的必要條件）：lane 以止損（止盈）出場、出場價卻比最後一份目標的止損（止盈）有利超過
當時點差 ⟹ 止損（止盈）是在兩份目標之間的盤中移動的，網關與券商端看不到 ⟹「執行偏差」（exit_path）。跳空越過止損
（出場價較差）券商端同樣會發生，不算。

離線基準能證明與不能證明的：
- 能：信號根、方向、加倉次數、出場根（重跑的決定與一次跑完的決定相同）；目標單表達得了引擎的部位（無效份數）。
- 不能：離線基準與 lane 是同一個引擎、同一段分鐘 ⟹ 進出場價、止損止盈改動兩邊必然相同，這幾項是自比；
  券商端真實的執行（點差、滑點、盤中移動止損、掛單重錨）只能靠紙上成交（exec_entry／exec_exit）與 exit_path 看，
  紙上成交仍是模擬（按 EA 報價成交，不經券商撮合），真正的執行要到小手數真倉才驗得到。

每一筆比對的項目（第九節）：信號根、方向、加倉次數、止損止盈改動（基準只有出場記錄：以止損出場的，lane 最後的
止損價須與出場價相差在點差內；以止盈出場的同理看止盈價）、出場根、進出場價差在當時記錄的點差內（lane 分鐘的
ask−bid）。另外每一份無效的目標持倉單（目標單仍表達不了的，例如結構類止損的掛單、附加條件的掛單入場）算一條
「無法表達」；掛單、分批止盈、加倉掛單已能表達，不再算。

不一致的分類（自動判，只是建議）：無法表達、缺資料、行情源不同（基準記錄自己寫明的報價來源與我方不同時才自動判，
並視為已說明）、執行偏差、未解釋。說明由人填在 ``explanations.json``（重跑保留，只新增不刪）。

說明只對寫下時的那條不一致有效：
- 無效目標的連續段，代號帶起訖 seq（``book:seq<首>-<尾>``）。說明只蓋住寫下時已有的那一段；之後段落變長，延長的
  部分是新的一條（``book:seq<尾+1>-<新尾>``），未說明。
- 逐筆的不一致綁定兩邊的數值（values_sha256）：寫下說明時（或改了說明文字時）綁定當時檔案裡的數值；之後數值變了
  ⟹ 說明不再算數（explanation_stale），要重新確認（改寫說明文字即重新綁定到最近一次對照的數值）。

已對照區間＝上線起到最後一份有效目標（through_utc）。之後的基準交易不剔除：lane 在那段時間是無效目標或缺目標 ⟹
算不一致；lane 還沒走到 ⟹「尚未比對」（after_horizon_pending）。

通過（第十三節第 5 項）：已對照區間滿 4 週（days_compared，不看牆上時鐘）或比對滿 20 筆，且沒有未說明的不一致
（包括每一段無效目標）；另要求至少比到 1 筆（一筆都沒有不算逐筆一致）。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import pandas as pd

from ..data import config

SCHEMA = "fx.live_compare"
SCHEMA_VERSION = 1
MIN_DAYS = 28
MIN_TRADES = 20
RUN_EVERY_S = 3600
CATEGORIES = ("無法表達", "缺資料", "行情源不同", "執行偏差", "未解釋")
#: 紙上成交對 lane 價格的執行容差（點，另加成交當時記下的點差）：目標發布與紙上成交都晚於引擎成交那一分鐘。
EXEC_ALLOW_PIPS = {"EURUSD": 2.0, "XAUUSD": 30.0}
DEFAULT_EXEC_ALLOW_PIPS = 2.0
AUTO_EXPLAINED = ("行情源不同",)
STOP_REASONS = ("止蝕", "保本止蝕", "移動止蝕")
TARGET_REASONS = ("止盈",)
OUR_SOURCES = ("fxcm", "福匯")
CHECK_TEXT = {"presence": "只有一邊有這筆交易", "signal_bar": "信號根", "direction": "方向",
              "pyramid_adds": "加倉次數", "entry_price": "入場價差", "exit_bar": "出場根", "exit_price": "出場價差",
              "stop_final": "止損改動（最後止損價對止損出場價）", "target_final": "止盈改動（最後止盈價對止盈出場價）",
              "book": "目標持倉單無法表達", "exec_entry": "紙上入場價對 lane 入場價（點差＋執行容差）",
              "exec_exit": "紙上出場價對 lane 出場價（點差＋執行容差）",
              "exit_path": "盤中移動的止損止盈（出場價對最後一份目標）"}
PRICE_CHECKS = ("entry_price", "exit_price", "stop_final", "target_final")
SIDE_MAP = {"long": "long", "short": "short", "buy": "long", "sell": "short", "多": "long", "空": "short"}
# 上游 trades.csv 的欄位（i7 影子盤只有前 25 欄）：shadow_trades.jsonl 的 trade 若是列表，按這個次序對欄。
LEGACY_COLUMNS = ["家族", "版本", "品種", "交易日", "方向", "入場時間", "入場價", "初始止蝕價", "1R價格",
                  "出場1時間", "出場1價", "出場1比例", "出場1原因", "出場2時間", "出場2價", "出場2比例", "出場2原因",
                  "點差成本", "滑點成本", "隔夜利息", "結果R", "成本檔次", "市況_趨勢", "市況_波動", "市況_牛熊"]


# ── 小工具 ─────────────────────────────────────────────
def _utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _iso(t) -> str | None:
    return None if t is None else _utc(t).isoformat()


def row_key(entry_time, side: str, seq: int) -> str:
    return f"{_utc(entry_time).strftime('%Y-%m-%dT%H:%MZ')}|{side}|{int(seq)}"


def _float(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _atomic_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def compare_dir(pipeline: str, settings: dict | None = None) -> Path:
    """FX_LIVE_COMPARE_DIR > settings.live_compare.directory > data/live_compare；每條管道一個子目錄。"""
    env = os.environ.get("FX_LIVE_COMPARE_DIR")
    if env:
        root = Path(env)
    else:
        settings = config.settings() if settings is None else settings
        raw = Path((settings.get("live_compare") or {}).get("directory") or "data/live_compare")
        root = raw if raw.is_absolute() else config.ROOT / raw
    return root / pipeline


# ── 基準記錄 ───────────────────────────────────────────
def trade_from_row(row: dict, *, quote_source=None, pyramid_adds=None) -> dict | None:
    """上游 trades.csv 一行（同欄同字串）→ 對照用的一筆。缺入場時間或方向 ⟹ None。"""
    try:
        entry = _utc(row["入場時間"])
    except (KeyError, TypeError, ValueError):
        return None
    side = SIDE_MAP.get(str(row.get("方向", "")).strip().lower(), SIDE_MAP.get(str(row.get("方向", "")).strip()))
    if side is None:
        return None
    exits = []
    for n in range(1, 5):
        t = row.get(f"出場{n}時間")
        if t:
            exits.append((_utc(t), _float(row.get(f"出場{n}價")), str(row.get(f"出場{n}原因") or "")))
    try:
        seq = int(str(row.get("持倉編號") or "1").strip() or 1)
    except ValueError:
        seq = 1
    return {"entry_time": entry, "side": side, "seq": seq, "entry_price": _float(row.get("入場價")),
            "initial_stop": _float(row.get("初始止蝕價")),
            "exit_time": exits[-1][0] if exits else None, "exit_price": exits[-1][1] if exits else None,
            "exit_reasons": [e[2] for e in exits], "pyramid_adds": pyramid_adds, "quote_source": quote_source}


def _read_trades_csv(path: Path, symbol: str, version: str | None) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = [dict(r) for r in csv.DictReader(fh)]
    out = []
    for r in rows:
        if r.get("品種") and r["品種"] != symbol:
            continue
        if version and r.get("版本") and r["版本"] != version:
            continue
        t = trade_from_row(r)
        if t is not None:
            out.append(t)
    return out


def _read_shadow_ledger(path: Path, symbol: str, version: str | None) -> list[dict]:
    """上游影子帳本 shadow_trades.jsonl：同一意圖取「正式」（同狀態取最後一行）；有福匯軌就只取福匯軌。"""
    recs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("kind") != "trade":
            continue
        trade = rec.get("trade")
        if isinstance(trade, list):
            cols = LEGACY_COLUMNS if len(trade) == len(LEGACY_COLUMNS) else None
            if cols is None:
                continue
            trade = dict(zip(cols, trade))
        if not isinstance(trade, dict):
            continue
        sym = rec.get("symbol") or trade.get("品種")
        if sym and sym != symbol:
            continue
        if version and rec.get("version") and rec["version"] != version:
            continue
        recs.append((rec, trade))
    if any(str(r.get("track") or "") == "福匯" for r, _ in recs):
        recs = [(r, t) for r, t in recs if str(r.get("track") or "") == "福匯"]
    best: dict = {}
    for n, (rec, trade) in enumerate(recs):
        key = rec.get("intent_id") or f"{trade.get('入場時間')}|{trade.get('方向')}|{trade.get('持倉編號', '1')}"
        rank = (1 if rec.get("status") == "正式" else 0, n)
        if key not in best or rank >= best[key][0]:
            best[key] = (rank, rec, trade)
    out = []
    for _, rec, trade in best.values():
        t = trade_from_row(trade, quote_source=rec.get("quote_source") or rec.get("track"))
        if t is not None:
            out.append(t)
    return sorted(out, key=lambda t: (t["entry_time"], t["seq"]))


def read_reference_dir(ref_dir: Path, *, symbol: str, version: str | None) -> dict:
    """reference/ 下的同事記錄：shadow_trades.jsonl 優先，其次 trades.csv。都沒有 ⟹ trades 為 None。"""
    ref_dir = Path(ref_dir)
    ledger, table = ref_dir / "shadow_trades.jsonl", ref_dir / "trades.csv"
    if ledger.is_file():
        return {"trades": _read_shadow_ledger(ledger, symbol, version), "files": [ledger.name]}
    if table.is_file():
        return {"trades": _read_trades_csv(table, symbol, version), "files": [table.name]}
    return {"trades": None, "files": []}


# ── lane 這一邊：由目標持倉單序列重建交易 ──────────────────────
def _main_of(lid: str) -> tuple[str, bool]:
    """(主倉 leg_id, 是否加倉腿)。分批的各段（":x<n>"／":r"）併回主倉；加倉腿 ".p<n>"（含其分批段）。"""
    base = lid.split(":", 1)[0]
    if ".p" in base:
        return base.split(".p", 1)[0], True
    return base, False


def _merge_tranches(legs: list[dict]) -> dict:
    """同一主倉的各段 → 一筆的意圖：止損（各段共用）、止盈（餘段的，沒有餘段取最遠一段）、餘下比例（各段合計）。"""
    if len(legs) == 1 and not (legs[0].get("risk_basis") or {}).get("tranche"):
        leg = legs[0]
        return {"stop": leg.get("stop"), "target": leg.get("target"),
                "fraction": (leg.get("risk_basis") or {}).get("remaining_fraction"), "leg": leg}
    rest = [leg for leg in legs if leg["risk_basis"]["tranche"]["index"] is None]
    side = legs[0]["side"]
    tps = [leg.get("target") for leg in legs if leg.get("target") is not None]
    far = (max(tps) if side == "long" else min(tps)) if tps else None
    return {"stop": legs[0].get("stop"), "target": rest[0].get("target") if rest else far,
            "fraction": round(sum(leg["risk_basis"]["tranche"]["fraction"] for leg in legs), 10), "leg": legs[0]}


def lane_trades(books: list[dict], start: pd.Timestamp) -> tuple[dict, list[dict], pd.Timestamp | None]:
    """(主倉 leg_id → 交易, 無效目標的連續段, 最後一份有效目標的判定根)。"""
    trades: dict[str, dict] = {}
    invalid, run = [], None
    last_ok = None
    for book in sorted(books, key=lambda b: b["seq"]):
        as_of = _utc(book["as_of_bar"])
        if book["status"] != "ok":
            if as_of < start:
                continue
            if run is not None and run["reason"] == book.get("invalid_reason") and run["last_seq"] == book["seq"] - 1:
                run.update(last_seq=book["seq"], last_bar=as_of.isoformat())
            else:
                run = {"first_seq": book["seq"], "last_seq": book["seq"], "first_bar": as_of.isoformat(),
                       "last_bar": as_of.isoformat(), "reason": book.get("invalid_reason"), "books": []}
                invalid.append(run)
            run["books"].append((book["seq"], as_of.isoformat()))
            continue
        run = None
        last_ok = as_of
        present = set()
        mains: dict[str, list] = {}
        adds = []
        for leg in book.get("positions") or []:
            main, add = _main_of(leg["leg_id"])
            if leg.get("state", "open") != "open":
                continue                                   # 待入場（下一分鐘開市成交的加倉）：成交後才算
            present.add(main)
            if add:
                adds.append((main, leg["leg_id"].split(":", 1)[0]))
                continue
            mains.setdefault(main, []).append(leg)
        for main, group in mains.items():
            merged = _merge_tranches(group)
            leg = merged["leg"]
            tr = trades.get(main)
            if tr is None or tr.get("exit_bar") is not None:
                if tr is not None:                         # 同一 leg_id 出場後又出現：前一筆另存，不覆寫
                    n = 2
                    while f"{main}@{n}" in trades:
                        n += 1
                    trades[f"{main}@{n}"] = tr
                entry = _utc(leg["entry_time"])
                try:
                    seq = int(main.rsplit("-", 1)[1])
                except (IndexError, ValueError):
                    seq = 1
                tr = trades[main] = {"leg_id": main, "entry_time": entry, "side": leg["side"], "seq": seq,
                                     "entry_price": leg.get("entry_price"), "signal_bar": as_of, "pyramid": set(),
                                     "stops": [], "targets": [], "fractions": [], "exit_bar": None,
                                     "invalid_during": []}
            if not tr["stops"] or tr["stops"][-1] != merged["stop"]:
                tr["stops"].append(merged["stop"])
            if not tr["targets"] or tr["targets"][-1] != merged["target"]:
                tr["targets"].append(merged["target"])
            frac = merged["fraction"]
            if not tr["fractions"] or tr["fractions"][-1] != frac:
                tr["fractions"].append(frac)
        for main, add_id in adds:
            if trades.get(main) is not None:
                trades[main]["pyramid"].add(add_id)
        for main, tr in trades.items():
            if tr["exit_bar"] is None and main not in present:
                tr["exit_bar"] = as_of
    for tr in trades.values():
        for r in invalid:
            if _utc(r["last_bar"]) >= tr["signal_bar"] and (tr["exit_bar"] is None or _utc(r["first_bar"]) < tr["exit_bar"]):
                tr["invalid_during"].append(r["first_seq"])
    kept = {k: v for k, v in trades.items() if v["entry_time"] >= start}
    return kept, invalid, last_ok


# ── 對照 ───────────────────────────────────────────────
def pass_status(days: int, trades: int, unexplained: int) -> tuple[bool, list[str]]:
    """days＝已對照區間的天數（到最後一份有效目標），不是牆上時鐘。"""
    reasons = []
    if days < MIN_DAYS and trades < MIN_TRADES:
        reasons.append(f"已對照區間未滿 4 週（{days} 天）且比對未滿 {MIN_TRADES} 筆（{trades} 筆）")
    if trades < 1:
        reasons.append("期內還沒有可比對的交易")
    if unexplained:
        reasons.append(f"有 {unexplained} 條不一致未說明")
    return not reasons, reasons


def _signal_bar_of(t: pd.Timestamp, through_of: dict, timeframe: str) -> pd.Timestamp:
    """一筆入場的信號根：引擎在判定根 B 收盤後第一根分鐘 m_B 落實決定 ⟹ 入場分鐘正是某個 m_B 時取該 B；
    否則（盤中觸發的成交）取入場分鐘所在判定 K 線的收盤，與 lane「第一份列出它的目標」同口徑。"""
    for b, m in through_of.items():
        if m == t:
            return b
    from .fx_next_lane import bucket_end
    return pd.Timestamp(bucket_end(int(t.timestamp() // 60), timeframe) * 60, unit="s", tz="UTC")


def _exit_bar_of(t: pd.Timestamp, through_of: dict) -> pd.Timestamp | None:
    """出場在 t 的交易：第一份不再列出它的目標＝重跑到 m_B ≥ t 的最早判定根 B。"""
    cands = [b for b, m in through_of.items() if m >= t]
    return min(cands) if cands else None


def _ours(source) -> bool | None:
    if not source:
        return None
    s = str(source).lower()
    return any(x in s for x in OUR_SOURCES)


def _values_sha(m: dict) -> str:
    """一條不一致的兩邊數值（說明綁定用）。"""
    doc = {"check": m["check"], "lane": m["lane"], "reference": m["reference"]}
    return hashlib.sha256(json.dumps(doc, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _span_id(first_seq: int, last_seq: int) -> str:
    return f"book:seq{int(first_seq)}-{int(last_seq)}"


def _has_text(it) -> bool:
    return isinstance(it, dict) and bool(str(it.get("explanation") or "").strip())


def _invalid_segments(run: dict, items: dict) -> list[dict]:
    """把一段連續的無效目標按已說明的起訖切開：從段首起，取已有說明、且尾 seq 不超過現尾的最長一段；其餘（延長的
    部分）是新的一段。每段的代號都帶起訖 seq，說明只蓋住寫下時已有的那一段。"""
    books = run["books"]
    out, i = [], 0
    while i < len(books):
        first = books[i][0]
        end = len(books) - 1
        for j in range(len(books) - 1, i - 1, -1):
            if _has_text(items.get(_span_id(first, books[j][0]))):
                end = j
                break
        out.append({"first_seq": first, "last_seq": books[end][0], "first_bar": books[i][1],
                    "last_bar": books[end][1], "reason": run["reason"]})
        i = end + 1
    return out


def compare(*, pipeline: str, strategy_id: str, timeframe: str, pip: float, start, now, books: list[dict],
            lane_exits: dict, through_of: dict, spread_at, reference: list[dict] | None, reference_meta: dict,
            paper_fills: list[dict], out_dir: Path, exec_allow_pips: float = DEFAULT_EXEC_ALLOW_PIPS) -> dict:
    """逐筆對照，寫 report.json、trades.jsonl、explanations.json（保留人工說明），返回報告。"""
    start, now = _utc(start), _utc(now)
    through_of = {_utc(k): _utc(v) for k, v in through_of.items()}
    lane, invalid, last_ok = lane_trades(books, start)
    # 已對照區間：到最後一份有效目標（重跑到的分鐘）；沒有有效目標 ⟹ 一筆都還沒對照
    horizon = None if last_ok is None else through_of.get(last_ok, last_ok)
    last_book_bar = max((_utc(b["as_of_bar"]) for b in books if _utc(b["as_of_bar"]) >= start), default=None)
    refs = [] if reference is None else [r for r in reference if r["entry_time"] >= start]
    # 配對：同入場分鐘＋方向＋持倉編號 → 同分鐘同編號（方向不同）→ 同方向同編號、入場相差不超過一根判定 K 線
    from .fx_next_registry import TIMEFRAME_MINUTES
    period = pd.Timedelta(minutes=TIMEFRAME_MINUTES.get(timeframe, 60))
    by_key = {row_key(r["entry_time"], r["side"], r["seq"]): r for r in refs}
    pairs, free_refs = [], dict(by_key)
    free_lane = []
    for tr in sorted(lane.values(), key=lambda t: (t["entry_time"], t["seq"])):
        k = row_key(tr["entry_time"], tr["side"], tr["seq"])
        if k in free_refs:
            pairs.append((tr, free_refs.pop(k)))
        else:
            free_lane.append(tr)
    rest = []
    for tr in free_lane:
        hit = next((k for k, r in free_refs.items() if r["entry_time"] == tr["entry_time"] and r["seq"] == tr["seq"]),
                   None)
        hit = hit or next((k for k, r in free_refs.items() if r["side"] == tr["side"] and r["seq"] == tr["seq"]
                           and abs(r["entry_time"] - tr["entry_time"]) <= period), None)
        if hit:
            pairs.append((tr, free_refs.pop(hit)))
        else:
            rest.append(tr)
    pairs += [(tr, None) for tr in rest] + [(None, r) for r in free_refs.values()]
    pairs.sort(key=lambda p: ((p[0] or p[1])["entry_time"], (p[0] or p[1])["seq"]))

    fills_by_leg: dict[str, list] = {}
    for f in paper_fills:
        fills_by_leg.setdefault(_main_of(str(f.get("leg_id")))[0], []).append(f)
    trades_per_leg: dict[str, int] = {}
    for tr in lane.values():
        trades_per_leg[tr["leg_id"]] = trades_per_leg.get(tr["leg_id"], 0) + 1
    ok_books = {_utc(b["as_of_bar"]): b for b in books if b["status"] == "ok"}
    allow = float(exec_allow_pips) * pip

    # 人工說明：explanations.json（只新增不刪；重跑保留）——先讀，無效段要按已說明的起訖切開
    out_dir = Path(out_dir)
    exp_path = out_dir / "explanations.json"
    try:
        exp = json.loads(exp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        exp = {}
    items = exp.get("items") if isinstance(exp.get("items"), dict) else {}

    rows, mismatches = [], []
    slips = []
    after_pending = after_mismatched = 0
    for tr, ref in pairs:
        base = tr or ref
        key = row_key(base["entry_time"], base["side"], base["seq"])
        lane_side = None
        if tr is not None:
            ex = lane_exits.get(row_key(tr["entry_time"], tr["side"], tr["seq"])) or {}
            lane_side = {"leg_id": tr["leg_id"], "entry_time": _iso(tr["entry_time"]), "side": tr["side"],
                         "seq": tr["seq"], "entry_price": tr["entry_price"], "signal_bar": _iso(tr["signal_bar"]),
                         "pyramid_adds": len(tr["pyramid"]), "stops": tr["stops"], "targets": tr["targets"],
                         "stop_changes": max(0, len(tr["stops"]) - 1),
                         "target_changes": max(0, len(tr["targets"]) - 1),
                         "partial_closes": max(0, len(tr["fractions"]) - 1),
                         "exit_bar": _iso(tr["exit_bar"]), "exit_time": _iso(ex.get("exit_time")),
                         "exit_price": ex.get("exit_price"), "exit_reasons": ex.get("exit_reasons"),
                         "open": tr["exit_bar"] is None}
        ref_side = None
        if ref is not None:
            ref_side = {"entry_time": _iso(ref["entry_time"]), "side": ref["side"], "seq": ref["seq"],
                        "entry_price": ref["entry_price"], "initial_stop": ref.get("initial_stop"),
                        "signal_bar": _iso(_signal_bar_of(ref["entry_time"], through_of, timeframe)),
                        "pyramid_adds": ref.get("pyramid_adds"), "exit_time": _iso(ref.get("exit_time")),
                        "exit_price": ref.get("exit_price"), "exit_reasons": ref.get("exit_reasons"),
                        "exit_bar": _iso(_exit_bar_of(ref["exit_time"], through_of)) if ref.get("exit_time") else None,
                        "quote_source": ref.get("quote_source")}
        checks, row_mm = {}, []
        ref_ours = _ours(ref.get("quote_source")) if ref else None

        def flag(check, category, lane_v, ref_v, detail):
            mid = f"{key}#{check}"
            if category == "未解釋" and check in PRICE_CHECKS and ref_ours is False:
                category = "行情源不同"
            row_mm.append(mid)
            mismatches.append({"id": mid, "trade": key, "check": check, "check_text": CHECK_TEXT[check],
                               "category": category, "lane": lane_v, "reference": ref_v, "detail": detail})

        def price_check(check, lv, rv, at, what):
            if lv is None or rv is None:
                checks[check] = {"ok": None, "lane": lv, "reference": rv}
                flag(check, "缺資料", lv, rv, f"{what}缺一邊的價格")
                return
            sp = spread_at(at) if at is not None else None
            if sp is None:
                checks[check] = {"ok": None, "lane": lv, "reference": rv}
                flag(check, "缺資料", lv, rv, f"{what}：沒有當時的點差記錄")
                return
            diff = abs(float(lv) - float(rv))
            ok = diff <= float(sp) + 1e-9
            checks[check] = {"ok": ok, "lane": lv, "reference": rv, "diff_pips": round(diff / pip, 3),
                             "spread_pips": round(float(sp) / pip, 3)}
            if not ok:
                flag(check, "未解釋", lv, rv, f"{what}相差 {diff / pip:.2f} 點，超過當時點差 {float(sp) / pip:.2f} 點")

        compared = True
        after = ref is not None and (horizon is None or ref["entry_time"] > horizon)
        if tr is None or ref is None:
            only = "lane" if ref is None else "基準"
            sig = tr["signal_bar"] if tr is not None else _signal_bar_of(ref["entry_time"], through_of, timeframe)
            covered = any(_utc(r["first_bar"]) <= sig <= _utc(r["last_bar"]) for r in invalid)
            if tr is not None and tr["exit_bar"] is None:
                compared = False                             # lane 仍持有、基準只記已平倉：還不能比
            elif after and not covered and (last_book_bar is None or sig > last_book_bar):
                compared = False                             # 在已對照區間之後、lane 還沒走到那根判定根
                after_pending += 1
                checks["presence"] = {"ok": None, "only": only,
                                      "note": "在已對照區間之後，lane 還沒有那根判定根的目標：尚未比對"}
            else:
                cat = "無法表達" if (tr is None and sig not in ok_books and covered) else "未解釋"
                checks["presence"] = {"ok": False, "only": only}
                detail = f"只有{only}有這筆交易"
                if after:
                    compared = False                         # 不一致照記，但 lane 沒表達過，不計入已比筆數
                    after_mismatched += 1
                    detail += ("（在已對照區間之後：lane 那時是無效目標）" if covered
                               else "（在已對照區間之後：lane 那時沒有目標）")
                flag("presence", cat, lane_side, ref_side, detail)
        else:
            checks["signal_bar"] = {"ok": lane_side["signal_bar"] == ref_side["signal_bar"],
                                    "lane": lane_side["signal_bar"], "reference": ref_side["signal_bar"]}
            if not checks["signal_bar"]["ok"]:
                flag("signal_bar", "無法表達" if tr["invalid_during"] and lane_side["signal_bar"] > ref_side["signal_bar"]
                     else "未解釋", lane_side["signal_bar"], ref_side["signal_bar"], "信號根不同")
            checks["direction"] = {"ok": tr["side"] == ref["side"], "lane": tr["side"], "reference": ref["side"]}
            if not checks["direction"]["ok"]:
                flag("direction", "未解釋", tr["side"], ref["side"], "方向不同")
            if ref.get("pyramid_adds") is None:
                checks["pyramid_adds"] = {"ok": None, "lane": len(tr["pyramid"]), "reference": None,
                                          "note": "基準沒有記加倉次數，不比"}
            else:
                ok = len(tr["pyramid"]) == int(ref["pyramid_adds"])
                checks["pyramid_adds"] = {"ok": ok, "lane": len(tr["pyramid"]), "reference": ref["pyramid_adds"]}
                if not ok:
                    flag("pyramid_adds", "無法表達" if tr["invalid_during"] else "未解釋", len(tr["pyramid"]),
                         ref["pyramid_adds"], "加倉次數不同")
            price_check("entry_price", tr["entry_price"], ref["entry_price"], tr["entry_time"], "入場價")
            ref_closed = ref.get("exit_time") is not None and (horizon is None or ref["exit_time"] <= horizon)
            if ref_closed or tr["exit_bar"] is not None:
                lane_exit_bar = lane_side["exit_bar"]
                ref_exit_bar = ref_side["exit_bar"] if ref_closed else None
                ok = lane_exit_bar == ref_exit_bar
                checks["exit_bar"] = {"ok": ok, "lane": lane_exit_bar, "reference": ref_exit_bar}
                if not ok:
                    flag("exit_bar", "無法表達" if tr["invalid_during"] else "未解釋", lane_exit_bar, ref_exit_bar,
                         "出場根不同" if lane_exit_bar and ref_exit_bar else
                         ("lane 已出場、基準仍持有" if lane_exit_bar else "基準已出場、lane 仍持有"))
                path_flagged = _exit_path_check(tr, lane_side, spread_at, pip, checks, flag)
                if ref_closed and tr["exit_bar"] is not None:
                    price_check("exit_price", lane_side["exit_price"], ref.get("exit_price"), ref["exit_time"], "出場價")
                    last_reason = (ref.get("exit_reasons") or [""])[-1]
                    if path_flagged:
                        pass                                 # 同一原因（盤中移動）已記一條，不重複
                    elif last_reason in STOP_REASONS:
                        price_check("stop_final", tr["stops"][-1] if tr["stops"] else None, ref.get("exit_price"),
                                    ref["exit_time"], "最後止損價對止損出場價")
                    elif last_reason in TARGET_REASONS:
                        price_check("target_final", tr["targets"][-1] if tr["targets"] else None,
                                    ref.get("exit_price"), ref["exit_time"], "最後止盈價對止盈出場價")
            else:
                compared = False                             # 兩邊都還持有：入場已比，出場待之後
        if tr is not None and ref is None and tr["exit_bar"] is not None:
            _exit_path_check(tr, lane_side, spread_at, pip, checks, flag)
        paper_side = None
        if tr is not None and fills_by_leg.get(tr["leg_id"]):
            paper_side = _paper_check(tr, lane_side, fills_by_leg[tr["leg_id"]], trades_per_leg[tr["leg_id"]],
                                      pip=pip, allow=allow, spread_at=spread_at, checks=checks, flag=flag, slips=slips)
        rows.append({"key": key, "compared": compared, "ok": not row_mm, "lane": lane_side, "reference": ref_side,
                     "paper": paper_side, "checks": checks, "mismatches": row_mm, "after_horizon": after})
    segments = []
    for r in invalid:
        for seg in _invalid_segments(r, items):
            segments.append(seg)
            rng = f"seq {seg['first_seq']}–{seg['last_seq']}（{seg['first_bar']} 至 {seg['last_bar']}）"
            mismatches.append({"id": _span_id(seg["first_seq"], seg["last_seq"]), "trade": None, "check": "book",
                               "check_text": CHECK_TEXT["book"], "category": "無法表達", "lane": seg,
                               "reference": None, "detail": f"目標持倉單無效 {rng}：{seg['reason']}"})

    live_ids = set()
    for m in mismatches:
        live_ids.add(m["id"])
        cur = _values_sha(m)
        it = items.get(m["id"])
        if not isinstance(it, dict):
            it = items[m["id"]] = {"explanation": "", "first_seen": now.isoformat()}
        text = str(it.get("explanation") or "").strip()
        if text:
            # 寫下（或改寫）說明時綁定當時檔案裡的數值（上一次對照寫下的 values_sha256）
            if it.get("explained_text") != text or not it.get("explained_values_sha256"):
                it["explained_values_sha256"] = it.get("values_sha256") or cur
                it["explained_text"] = text
            bound = it["explained_values_sha256"] == cur
        else:
            it.pop("explained_values_sha256", None)
            it.pop("explained_text", None)
            bound = False
        it.update(category=m["category"], check=m["check_text"], trade=m["trade"], detail=m["detail"], present=True,
                  values_sha256=cur)
        m["explanation"] = text
        m["explanation_stale"] = bool(text) and not bound
        m["explained"] = (bool(text) and bound) or m["category"] in AUTO_EXPLAINED
        if m["explanation_stale"]:
            m["detail"] += "（說明寫於數值不同時，不再算數：確認仍適用請改寫說明）"
    for mid, it in list(items.items()):
        if mid not in live_ids:
            if mid.startswith("book:") and not _has_text(it):
                del items[mid]                               # 沒說明的舊無效段（段已變長、換了代號）：不留殘骸
            elif isinstance(it, dict):
                it["present"] = False
    exp = {"schema": f"{SCHEMA}.explanations", "pipeline": pipeline,
           "note": ("逐條填 explanation（不一致的原因）；重跑對照會保留。present=false 表示最近一次對照已沒有這條。"
                    "說明綁定寫下時的數值（explained_values_sha256）：數值變了就不再算數，改寫說明即重新綁定。"
                    "無效目標的代號帶起訖 seq，說明只蓋住那一段。"),
           "items": dict(sorted(items.items()))}
    _atomic_text(exp_path, json.dumps(exp, ensure_ascii=False, indent=1) + "\n")

    compared_rows = [r for r in rows if r["compared"]]
    unexplained = sum(1 for m in mismatches if not m["explained"])
    days_wall = max(0, int((now - start) / pd.Timedelta(days=1)))
    days_compared = 0 if horizon is None else max(0, int((horizon - start) / pd.Timedelta(days=1)))
    passed, why = pass_status(days_compared, len(compared_rows), unexplained)
    by_cat = {c: sum(1 for m in mismatches if m["category"] == c) for c in CATEGORIES}
    n_books = sum(1 for b in books if _utc(b["as_of_bar"]) >= start)
    n_invalid = sum(len(r["books"]) for r in invalid)
    summary = {"start_date": start.date().isoformat(), "start_utc": start.isoformat(), "days_elapsed": days_wall,
               "days_compared": days_compared,
               "trades_compared": len(compared_rows), "matched": sum(1 for r in compared_rows if r["ok"]),
               "mismatched_trades": sum(1 for r in compared_rows if not r["ok"]),
               "open_not_compared": sum(1 for r in rows if not r["compared"] and not r["after_horizon"]),
               "after_horizon_pending": after_pending, "after_horizon_mismatched": after_mismatched,
               "mismatches": len(mismatches),
               "unexplained": unexplained, "stale_explanations": sum(1 for m in mismatches if m["explanation_stale"]),
               "by_category": by_cat, "invalid_books": n_invalid,
               "invalid_share": round(n_invalid / n_books, 4) if n_books else None,
               "invalid_spans": len(segments),
               "invalid_spans_unexplained": sum(1 for m in mismatches if m["check"] == "book" and not m["explained"]),
               "paper": {"fills": len(paper_fills), "trades_with_fills": sum(1 for r in rows if r["paper"]),
                         "avg_slippage_pips": round(sum(slips) / len(slips), 3) if slips else None,
                         "max_abs_slippage_pips": max((abs(x) for x in slips), default=None),
                         "exec_allow_pips": float(exec_allow_pips)},
               "pass": passed, "pass_reasons": why, "criteria": {"min_days": MIN_DAYS, "min_trades": MIN_TRADES,
                                                                 "unexplained": 0, "days_measured_to": "through_utc"}}
    report = {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "pipeline": pipeline, "strategy_id": strategy_id,
              "timeframe": timeframe, "generated_at": now.isoformat(), "start_utc": start.isoformat(),
              "through_utc": _iso(horizon), "last_book": _iso(last_ok),
              "last_seq": max((b["seq"] for b in books), default=None),
              "reference": reference_meta, "summary": summary, "mismatches": mismatches,
              "rows_file": "trades.jsonl", "explanations_file": "explanations.json"}
    _atomic_text(out_dir / "trades.jsonl",
                 "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows))
    _atomic_text(out_dir / "report.json", json.dumps(report, ensure_ascii=False, indent=1, default=str) + "\n")
    return report


def _exit_path_check(tr, lane_side, spread_at, pip, checks, flag) -> bool:
    """lane 以止損（止盈）出場、出場價比最後一份目標的止損（止盈）有利超過當時點差 ⟹ 盤中移動，網關看不到。"""
    price, reasons = lane_side.get("exit_price"), lane_side.get("exit_reasons") or []
    if tr["exit_bar"] is None or price is None or not reasons or lane_side.get("exit_time") is None:
        return False
    reason = reasons[-1]
    d = 1 if tr["side"] == "long" else -1
    if reason in STOP_REASONS:
        level, what = (tr["stops"][-1] if tr["stops"] else None), "止損"
        if level is None:
            return False
        beyond = (float(price) - float(level)) * d               # 正＝比目標的止損有利
    elif reason in TARGET_REASONS:
        level, what = (tr["targets"][-1] if tr["targets"] else None), "止盈"
        beyond = None if level is None else (float(level) - float(price)) * d   # 正＝未到目標的止盈就出場
    else:
        return False
    sp = spread_at(lane_side["exit_time"])
    tol = (0.0 if sp is None else float(sp)) + 1e-9
    if level is None:
        ok, detail = False, f"引擎以{what}出場（{price}），但最後一份目標沒有{what}：券商端不會在那裡出場"
    else:
        ok = beyond <= tol
        detail = (f"引擎以{what}在 {price} 出場，最後一份目標的{what}是 {level}（相差 {abs(beyond) / pip:.2f} 點）："
                  f"{what}在兩份目標之間的盤中移動，網關與券商端看不到")
    checks["exit_path"] = {"ok": ok, "lane": price, "book_level": level, "reason": reason}
    if not ok:
        flag("exit_path", "執行偏差", {"exit_price": price, "exit_reason": reason, "exit_time": lane_side["exit_time"]},
             {"book_level": level}, detail)
    return not ok


def _paper_check(tr, lane_side, fl, n_trades, *, pip, allow, spread_at, checks, flag, slips) -> dict:
    """紙上成交對 lane 進出場價：相差超過成交當時的點差＋執行容差 ⟹ 執行偏差。"""
    d = 1 if tr["side"] == "long" else -1
    if n_trades > 1:
        return {"fills": len(fl), "note": "同一 leg 有多筆交易，紙上成交無法逐筆歸屬，不比"}
    opens = [f for f in fl if f["op"] in ("open", "trigger") and _main_of(f["leg_id"])[1] is False]
    closes = [f for f in fl if f["op"] in ("close", "sl", "tp") and _main_of(f["leg_id"])[1] is False]
    paper_side = {"fills": len(fl), "entry_price": opens[0]["price"] if opens else None,
                  "exit_price": closes[-1]["price"] if closes else None,
                  "entry_slippage_pips": None, "exit_slippage_pips": None}

    def quote_spread(f, at):
        q = f.get("quote") or {}
        try:
            sp = float(q["ask"]) - float(q["bid"])
            return sp if sp >= 0 else None
        except (KeyError, TypeError, ValueError):
            return spread_at(at) if at is not None else None

    def exec_check(check, paper_px, lane_px, f, at, what):
        sp = quote_spread(f, at)
        diff = abs(float(paper_px) - float(lane_px))
        if sp is None:
            checks[check] = {"ok": None, "paper": paper_px, "lane": lane_px, "note": "沒有成交當時的點差"}
            return
        ok = diff <= sp + allow + 1e-9
        checks[check] = {"ok": ok, "paper": paper_px, "lane": lane_px, "diff_pips": round(diff / pip, 3),
                         "spread_pips": round(sp / pip, 3), "allow_pips": round(allow / pip, 3)}
        if not ok:
            flag(check, "執行偏差", {"price": lane_px}, {"paper_price": paper_px, "quote": f.get("quote")},
                 f"{what}紙上 {paper_px}、lane {lane_px}，相差 {diff / pip:.2f} 點，超過成交時點差 {sp / pip:.2f} 點"
                 f"＋執行容差 {allow / pip:.2f} 點")

    if opens and tr["entry_price"] is not None:
        paper_side["entry_slippage_pips"] = round((opens[0]["price"] - tr["entry_price"]) * d / pip, 3)
        slips.append(paper_side["entry_slippage_pips"])
        exec_check("exec_entry", opens[0]["price"], tr["entry_price"], opens[0], tr["entry_time"], "入場價")
    if closes and lane_side and lane_side.get("exit_price") is not None and tr["exit_bar"] is not None:
        paper_side["exit_slippage_pips"] = round((lane_side["exit_price"] - closes[-1]["price"]) * d / pip, 3)
        slips.append(paper_side["exit_slippage_pips"])
        exec_check("exec_exit", closes[-1]["price"], lane_side["exit_price"], closes[-1],
                   lane_side.get("exit_time"), "出場價")
    return paper_side


# ── 真數據：一條管道 ─────────────────────────────────────
def _read_books(path: Path) -> list[dict]:
    from .target_book import decode_book
    if not path.is_file():
        return []
    data = path.read_bytes()
    lines = data.split(b"\n")[:-1]                       # 檔尾半行屬於生產者，忽略
    return [decode_book(x.decode("utf-8")) for x in lines if x.strip()]


def _lane_exits(path: Path) -> dict:
    out = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        t = trade_from_row(json.loads(line)["row"])
        if t is not None:
            out[row_key(t["entry_time"], t["side"], t["seq"])] = {
                "exit_time": t["exit_time"], "exit_price": t["exit_price"], "exit_reasons": t["exit_reasons"]}
    return out


def paper_fills_from_journal(journal: Path, strategy_id: str) -> list[dict]:
    """唯讀讀網關帳本裡這條策略的紙上成交（沒有帳本 ⟹ 空）。"""
    if not Path(journal).is_file():
        return []
    db = sqlite3.connect(f"file:{journal}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT data FROM events WHERE kind='paper_fill' AND strategy=? ORDER BY id",
                          (strategy_id,)).fetchall()
    finally:
        db.close()
    return [json.loads(r[0]) for r in rows]


def offline_reference(spec, bars: pd.DataFrame, settings: dict) -> tuple[list[dict], dict]:
    from .fx_next_equivalence import offline_run
    run, res = offline_run(spec, bars, settings)
    out = []
    for t in run["trades"]:
        row = dict(zip(run["columns"], t["row"]))
        tr = trade_from_row(row, pyramid_adds=len(t.get("pyramid_legs") or []))
        if tr is not None and tr["entry_time"] >= spec.go_live:
            out.append(tr)
    meta = {"kind": "offline", "elapsed_s": res.get("elapsed_s"), "engine_code_sha256": res.get("engine_code_sha256"),
            "trades_total": len(out), "end_of_data_dropped":
                int((run.get("diagnostics") or {}).get("end_of_data_dropped", 0))}
    return out, meta


def run_pipeline(spec, settings: dict | None = None, *, now=None) -> dict:
    """真數據上跑一條管道的對照：只讀 lane、目標、網關帳本；只寫 data/live_compare/<管道>/。"""
    from .fx_next_equivalence import lane_bars
    from .fx_next_lane import PRICE_FIELDS, _arrays, decision_events, lane_root
    from .gateway import JOURNAL_FILE
    from .recorder import targets_root
    from .routing import gateway_dir
    settings = config.settings() if settings is None else settings
    if not spec.compare:
        raise ValueError(f"{spec.id} 沒有登記紙上對照（compare）")
    if spec.problem:
        raise ValueError(f"{spec.id} 登記不合格：{spec.problem}")
    out_dir = compare_dir(spec.id, settings)
    root = lane_root(settings)
    lane_dir = root / spec.id
    books = _read_books(targets_root(root, settings) / spec.id / "targets.jsonl")
    if not books:
        raise ValueError(f"{spec.id} 還沒有目標持倉單")
    bars = lane_bars(lane_dir)
    minutes = _arrays(bars[["time", *PRICE_FIELDS]])[0]
    events = decision_events(minutes, spec.timeframe, int(spec.go_live.timestamp() // 60), None)
    through_of = {pd.Timestamp(b * 60, unit="s", tz="UTC"): pd.Timestamp(m * 60, unit="s", tz="UTC")
                  for b, m, _ in events}
    spread = (bars.set_index("time")["ask_open"] - bars.set_index("time")["bid_open"])
    spread = spread[~spread.index.duplicated(keep="last")]

    def spread_at(t):
        v = spread.get(_utc(t).floor("min"))
        return None if v is None or pd.isna(v) or v < 0 else float(v)

    wanted = spec.compare["reference"]
    colleague = read_reference_dir(out_dir / "reference", symbol=spec.symbol, version=None)
    if wanted == "colleague" or (wanted == "auto" and colleague["trades"] is not None):
        refs = colleague["trades"]
        meta = {"kind": "colleague", "requested": wanted, "files": colleague["files"],
                "note": None if refs is not None else "reference/ 下沒有同事記錄（shadow_trades.jsonl 或 trades.csv）"}
    else:
        refs, meta = offline_reference(spec, bars, settings)
        meta["requested"] = wanted
    if refs is None:
        raise ValueError(meta["note"])
    pip = float(config.symbols()[spec.symbol]["pip_size"])
    fills = paper_fills_from_journal(gateway_dir(settings) / JOURNAL_FILE, spec.strategy_id)
    return compare(pipeline=spec.id, strategy_id=spec.strategy_id, timeframe=spec.timeframe, pip=pip,
                   start=spec.compare["start_utc"], now=now or pd.Timestamp.now(tz="UTC"), books=books,
                   lane_exits=_lane_exits(lane_dir / "trades.jsonl"), through_of=through_of, spread_at=spread_at,
                   reference=refs, reference_meta=meta, paper_fills=fills, out_dir=out_dir,
                   exec_allow_pips=EXEC_ALLOW_PIPS.get(spec.symbol, DEFAULT_EXEC_ALLOW_PIPS))


def read_report(pipeline: str, settings: dict | None = None) -> dict | None:
    d = compare_dir(pipeline, settings)
    try:
        rep = json.loads((d / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rep = None
    try:
        err = json.loads((d / "last_error.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        err = None
    if rep is None and err is None:
        return None
    rep = dict(rep or {})
    if err and (not rep.get("generated_at") or err.get("at", "") > rep.get("generated_at", "")):
        rep["last_error"] = err
    return rep


def summary_text(pipeline: str, rep: dict | None) -> str:
    """給選單列、控制台的一句話（不寫路徑、節號、機制詞）。"""
    if not rep:
        return f"{pipeline} 紙上對照：尚未產生結果"
    if not rep.get("summary"):
        return f"{pipeline} 紙上對照：最近一次執行失敗，尚無結果"
    s = rep["summary"]
    compared = s.get("days_compared")
    span = "" if compared is None or compared == s["days_elapsed"] else f"（已對照 {compared} 天）"
    text = (f"{pipeline} 紙上對照：第 {s['days_elapsed']} 天{span}，已比 {s['trades_compared']} 筆、一致 {s['matched']} 筆、"
            f"不一致未說明 {s['unexplained']} 條；" + ("已達通過標準" if s["pass"] else "未達通過標準（需滿 4 週或 20 筆，且每條不一致都有說明）"))
    if rep.get("last_error"):
        text += "；最近一次重跑失敗"
    return text


class Scheduler:
    """fx-next lane 的長駐循環裡調用：有 compare 登記的管道，有新判定根且距上次至少一小時才重跑對照。

    對照（整段離線回測）在背景線程跑，lane 主循環只負責排程、立刻返回：目標發布永不等對照。同一時刻最多一個
    對照在跑（一把鎖）；上一個還沒跑完，這一輪不排新的（不重疊），下一輪再看。"""

    def __init__(self, runner=None):
        self.state: dict[str, dict] = {}
        self._runner = runner
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _load(self, pid, settings):
        rep = read_report(pid, settings) or {}
        at = rep.get("generated_at") or (rep.get("last_error") or {}).get("at")
        return {"at": None if not at else _utc(at), "seq": rep.get("last_seq")}

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def maybe_run(self, spec, now, *, last_seq, settings) -> bool:
        """返回 True＝這一次排了對照（在背景跑）。"""
        cmp_ = getattr(spec, "compare", None)
        if not cmp_ or spec.problem or last_seq is None:
            return False
        now = _utc(now)
        if now < _utc(cmp_["start_utc"]):
            return False
        if self.busy:
            return False
        st = self.state.get(spec.id)
        if st is None:
            st = self.state[spec.id] = self._load(spec.id, settings)
        if st["at"] is not None and (now - st["at"]).total_seconds() < RUN_EVERY_S:
            return False
        if st["seq"] is not None and last_seq <= st["seq"]:
            return False
        st["at"], st["seq"] = now, last_seq
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = threading.Thread(target=self._run_one, args=(spec, now, settings),
                                            name=f"paper-compare-{spec.id}", daemon=True)
            self._thread.start()
        return True

    def _run_one(self, spec, now, settings):
        started = time.monotonic()
        try:
            (self._runner or run_pipeline)(spec, settings)
        except Exception as exc:                          # 對照失敗不影響 lane：記下原因，下一小時再試
            try:
                _atomic_text(compare_dir(spec.id, settings) / "last_error.json", json.dumps(
                    {"at": now.isoformat(), "error": f"{type(exc).__name__}: {exc}",
                     "elapsed_s": round(time.monotonic() - started, 3)}, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def wait(self, timeout: float | None = None) -> bool:
        """等背景的對照跑完（測試、關閉時用）。返回 True＝沒有在跑的了。"""
        with self._lock:
            t = self._thread
        if t is not None:
            t.join(timeout)
            return not t.is_alive()
        return True
