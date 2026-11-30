"""fx-next lane 與離線第二後端逐筆對照（實盤並軌 P2 驗收 §十一：與其離線回測逐筆一致）。

做法：把 lane 實際用過的分鐘（凍結的暖機快照＋已接收的 MT4 分鐘）原樣寫進臨時目錄的 M1 格式，用離線第二後端
``fx_next_backend.run_rule_yaml``（一次跑完的工作端）跑同一份規則、同一個起點與暖機起點，然後：

1. 交易：lane 記下的已平倉交易（trades.jsonl）＝ 離線結果中「入場不早於上線、在 lane 最後一次重跑之前出場」的
   交易，逐筆所有欄位字串相同（上游 trades.csv 同一欄位口徑）；
2. 持倉：每一份目標持倉單（as_of_bar＝B、重跑到 m_B）裡的部位 ＝ 離線結果中「入場 ≤ m_B 且出場 > m_B」的交易，
   逐筆比對入場時刻、方向、持倉編號、入場價、初始止損（由 entry_stop_distance_pips 還原）。只比主倉：加倉腿
   （".p<n>"，離線併在主倉那一筆）不另比；分批的各段（同一 tranche group）算一筆；待入場（state entering）不比；
   掛單成交的主倉 leg_id 以 "-o" 結尾（落單時刻編號），不比持倉編號。

離線後端平時只准調參段；這裡是對照 lane 自己的前向數據，傳入只供本次使用的分段設定（不寫任何策略目錄、不進篩選）。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pandas as pd

from ..data import config, store
from ..external import fx_next_backend as fnb
from .fx_next_lane import PRICE_FIELDS, _arrays, _norm_bars, decision_events, lane_root
from .fx_next_registry import load_registry
from .recorder import targets_root
from .target_book import decode_book

OPEN_SEGMENTS = {"tune": ["2015-01-01", "2100-01-01"], "validate": ["2100-01-01", "2100-06-01"],
                 "holdout": ["2100-06-01", None]}


def _exit_time(row: dict):
    times = [row.get(f"出場{n}時間") for n in range(1, 5)]
    times = [t for t in times if t]
    return pd.Timestamp(times[-1]) if times else None


def lane_bars(lane_dir: Path) -> pd.DataFrame:
    warm = _norm_bars(pd.read_parquet(lane_dir / "warmup.parquet"))
    days = sorted((lane_dir / "bars").glob("*.parquet"))
    live = [_norm_bars(pd.read_parquet(p)) for p in days]
    return pd.concat([warm, *live], ignore_index=True)


def offline_run(spec, bars: pd.DataFrame, settings: dict) -> tuple[dict, dict]:
    """用 lane 實際用過的分鐘（bars）在臨時目錄跑一次離線第二後端；返回 (該版本的 run, 整份結果)。"""
    minutes = _arrays(bars[["time", *PRICE_FIELDS]])[0]
    local = spec.go_live.tz_convert("America/New_York")
    start = (local.normalize().tz_localize(None) + pd.Timedelta(days=1 if local.hour >= 17 else 0)).date()
    # 結束日放在數據之後（與上游 live.trading_window 同理）：離線引擎不在期內觸發「期末時間平倉」，
    # 數據結尾仍持有的部位同樣被剔除，與 lane 的口徑一致。
    end = (pd.Timestamp(int(minutes[-1]) * 60, unit="s", tz="UTC") + pd.Timedelta(days=3)).date()
    with tempfile.TemporaryDirectory(prefix="fxnext-equiv-") as tmp:
        data_dir = Path(tmp) / "data"
        frame = bars.drop(columns=["backfill"]).copy()
        store.merge_write(data_dir, spec.symbol, frame)
        run_settings = dict(settings)
        run_settings["fx_next_backend"] = dict(settings.get("fx_next_backend") or {}, warmup_days=spec.warmup_days)
        res = fnb.run_rule_yaml(spec.rule.read_text(encoding="utf-8"), symbol=spec.symbol, start=str(start),
                                end=str(end), tier="normal", version=spec.version, data_dir=data_dir,
                                segments=OPEN_SEGMENTS, settings=run_settings)
    (run,) = res["runs"]
    return run, res


def compare_with_offline(spec, *, lane_dir: Path, targets_path: Path, settings: dict | None = None) -> dict:
    settings = config.settings() if settings is None else settings
    bars = lane_bars(lane_dir)
    books = [decode_book(line) for line in targets_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    trades = [json.loads(line) for line in (lane_dir / "trades.jsonl").read_text(encoding="utf-8").splitlines()
              if line.strip()] if (lane_dir / "trades.jsonl").exists() else []
    minutes = _arrays(bars[["time", *PRICE_FIELDS]])[0]
    go_min = int(spec.go_live.timestamp() // 60)
    events = decision_events(minutes, spec.timeframe, go_min, None)
    through_of = {pd.Timestamp(b * 60, unit="s", tz="UTC").isoformat(): m for b, m, _ in events}
    if not books:
        return {"ok": False, "reason": "lane 還沒有目標持倉單"}
    last_through = max(through_of[b["as_of_bar"]] for b in books)
    run, res = offline_run(spec, bars, settings)
    offline = [dict(zip(run["columns"], t["row"])) for t in run["trades"]]
    offline = [r for r in offline if pd.Timestamp(r["入場時間"]) >= spec.go_live]
    cutoff = pd.Timestamp(last_through * 60, unit="s", tz="UTC")
    closed = [r for r in offline if (_exit_time(r) is not None and _exit_time(r) <= cutoff)]
    lane_rows = [t["row"] for t in trades]
    trade_mismatch = []
    if len(lane_rows) != len(closed):
        trade_mismatch.append(f"筆數不同：lane {len(lane_rows)}，離線 {len(closed)}")
    for n, (mine, theirs) in enumerate(zip(lane_rows, closed), 1):
        diff = [k for k in mine if mine[k] != theirs.get(k)]
        if diff:
            trade_mismatch.append(f"第 {n} 筆欄位不同：{diff[:5]}")
    holding_mismatch, legs_checked, books_checked = [], 0, 0
    final_open = {leg["leg_id"] for leg in (books[-1]["positions"] or [])}
    dropped_legs: set[str] = set()
    dropped_offline = int((run.get("diagnostics") or {}).get("end_of_data_dropped", 0))
    pip = float(config.symbols()[spec.symbol]["pip_size"])
    for book in books:
        if book["status"] != "ok":
            holding_mismatch.append(f"seq {book['seq']} 是 invalid：{book['invalid_reason']}")
            continue
        books_checked += 1
        m = pd.Timestamp(through_of[book["as_of_bar"]] * 60, unit="s", tz="UTC")
        expect = sorted((r for r in offline if pd.Timestamp(r["入場時間"]) <= m
                         and (_exit_time(r) is None or _exit_time(r) > m)),
                        key=lambda r: (r["入場時間"], r.get("持倉編號", "1")))
        seen_groups, got = set(), []
        for leg in sorted(book["positions"], key=lambda leg: (leg["entry_time"] or "", leg["leg_id"])):
            grp = (leg["risk_basis"].get("tranche") or {}).get("group")
            if leg["state"] != "open" or ".p" in leg["leg_id"] or (grp is not None and grp in seen_groups):
                continue
            if grp is not None:
                seen_groups.add(grp)
            got.append(leg)
        # 數據結尾仍持有的部位：離線引擎同樣剔除（不出現在逐筆），只有診斷計數 end_of_data_dropped。
        # 這些 leg 只准出現在最後一份目標裡、在離線逐筆裡找不到入場，且總數等於離線的剔除數。
        known = {(r["入場時間"], r["方向"]) for r in offline}
        open_now = [leg for leg in got if (pd.Timestamp(leg["entry_time"]).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                           leg["side"]) not in known]
        for leg in open_now:
            if leg["leg_id"] not in final_open:
                holding_mismatch.append(f"seq {book['seq']} 部位 {leg['leg_id']} 離線沒有，且不是期末仍持有的部位")
            dropped_legs.add(leg["leg_id"])
        got = [leg for leg in got if leg not in open_now]
        if len(expect) != len(got):
            holding_mismatch.append(f"seq {book['seq']}（{book['as_of_bar']}）部位數 lane {len(got)}、離線 {len(expect)}")
            continue
        for leg, row in zip(got, expect):
            legs_checked += 1
            # trades.csv 的價格欄按品種小數位四捨五入（例如 1.73775），引擎內部是全精度：容差取半個顯示單位。
            text = row["初始止蝕價"]
            places = len(text.split(".")[1]) if "." in text else 0
            tol = 0.5 * 10 ** -places + 1e-12
            entry_text = row["入場價"]
            entry_places = len(entry_text.split(".")[1]) if "." in entry_text else 0
            initial_lane = leg["entry_price"] - (1 if leg["side"] == "long" else -1) \
                * leg["risk_basis"]["entry_stop_distance_pips"] * pip
            ok = (pd.Timestamp(leg["entry_time"]) == pd.Timestamp(row["入場時間"])
                  and leg["side"] == row["方向"]
                  and (leg["leg_id"].split(":", 1)[0].endswith(f"-{row.get('持倉編號', '1')}")
                       or leg["leg_id"].split(":", 1)[0].endswith("-o"))
                  and abs(leg["entry_price"] - float(entry_text)) <= 0.5 * 10 ** -entry_places + 1e-12
                  and abs(initial_lane - float(text)) <= tol + 1e-6 * pip)
            if not ok:
                holding_mismatch.append(f"seq {book['seq']} 部位 {leg['leg_id']} 與離線 {row['入場時間']} 不同")
    if len(dropped_legs) != dropped_offline:
        holding_mismatch.append(f"期末仍持有：lane {len(dropped_legs)} 個 leg，離線剔除 {dropped_offline} 筆")
    return {"ok": not trade_mismatch and not holding_mismatch,
            "open_at_end_lane": sorted(dropped_legs), "open_at_end_offline_dropped": dropped_offline,
            "books": len(books), "books_checked": books_checked, "legs_checked": legs_checked,
            "lane_trades": len(lane_rows), "offline_trades_in_window": len(closed),
            "offline_trades_total": len(offline), "last_through": cutoff.isoformat(),
            "minutes": int(len(bars)), "offline_elapsed_s": res["elapsed_s"],
            "trade_mismatch": trade_mismatch[:20], "holding_mismatch": holding_mismatch[:20]}


def verify(pipeline: str, settings: dict | None = None, registry: Path | None = None) -> dict:
    settings = config.settings() if settings is None else settings
    specs = {s.id: s for s in load_registry(registry, settings)}
    if pipeline not in specs:
        raise ValueError(f"登記表沒有管道 {pipeline}")
    root = lane_root(settings)
    return compare_with_offline(specs[pipeline], lane_dir=root / pipeline,
                                targets_path=targets_root(root, settings) / pipeline / "targets.jsonl",
                                settings=settings)


__all__ = ["compare_with_offline", "verify", "lane_bars", "offline_run"]
