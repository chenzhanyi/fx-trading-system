#!/usr/bin/env python3
"""Read-only home recovery checklist for the Demo shadow ledgers."""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fx.data import config  # noqa: E402
from fx.shadow.runner import journal_root, journals, load_closures, reconcile  # noqa: E402
from fx.bridge.livestore import LiveStore  # noqa: E402
from fx.bridge.httpd import paths_from_settings  # noqa: E402


START = "2026-11-17T06:45:00+00:00"
DEMO = "fxcm-usddemo02"


def build_report(settings, root: Path, live_dir: Path) -> dict:
    store = LiveStore(live_dir)
    closures = load_closures((settings.get("shadow") or {}).get("closures", []))
    rows = []
    for journal in journals(root):
        cfg, status = journal.info()
        if cfg.get("source") != DEMO:
            continue
        symbol = cfg.get("symbol")
        market = store.read(DEMO, symbol)
        coverage = {
            "first_bar": market["time"].min().isoformat() if len(market) else None,
            "last_bar": market["time"].max().isoformat() if len(market) else None,
            "data_after_start_present": bool(len(market) and market["time"].max().isoformat() >= START),
            "status": "needs_review",
            "reason": "全段覆蓋需按 M1 與應交易時段逐段核對；存在斷點以外的資料不代表完整覆蓋。",
        }
        result = reconcile(journal, closures.get((DEMO, symbol), ()))
        snapshot = journal.read_snapshot(limit=-1)
        execution = status.get("execution") or {}
        rows.append({"pipeline": cfg["id"], "symbol": symbol, "timeframe": cfg["timeframe"],
                     "stopped_at": status.get("as_of"), "compare": result, "market_coverage": coverage,
                     "closed_trades": len(snapshot["trades"]), "open_position": execution.get("position"),
                     "open_position_review": "需按 M1 逐根判斷止損／止盈；腳本不代判"})
    return {"read_only": True, "recovery_start": START, "source": DEMO, "pipelines": rows,
            "manual_checks": [
                          "確認 EA 回補涵蓋 2026-11-17T06:45:00Z 起的全段缺口。",
                          "逐條核對 compare 結果；共四條時應全部通過。",
                          "fxcm-eur-ma 未平倉多單：按回補 M1 逐根核對斷網期間止損／止盈，不以此腳本自動判定。",
                          "黃金每日休市及週末前後的行情接續需人工核對。",
            ]}


def main() -> int:
    settings = config.settings()
    root = journal_root(settings)
    live_dir, _bridge_state = paths_from_settings(settings, config.ROOT)
    report = build_report(settings, root, live_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if any(row["compare"].get("passed") is False for row in report["pipelines"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
