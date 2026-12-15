"""Compare complete closed trades in the calendar overlap of enrolled shadow pipelines."""
from __future__ import annotations

import json
import math
from datetime import timedelta
from pathlib import Path

from .readonly import LedgerReadError, pipeline_ids, read_pipeline, utc_stamp
from .runner import ID_RE

MINIMUM_DURATION = timedelta(days=14)


def _number(record, field):
    value = record[field]
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("成交金額或點數無效")
    return value


def _metrics(trades, start, end):
    """Measure complete trade lifecycles and realized (including partial exit) drawdown."""
    if not isinstance(trades, list):
        raise ValueError("缺少平倉明細")
    usd, pips, costs = [], [], []
    settlements = []
    for trade in trades:
        entered, closed = utc_stamp(trade["entry_time"]), utc_stamp(trade["exit_time"])
        if entered > closed:
            raise ValueError("平倉早於開倉")
        if entered < start or closed > end:
            continue
        net = _number(trade, "pnl_usd")
        usd.append(net)
        pips.append(_number(trade, "pnl_pips"))
        costs.append(_number(trade, "cost_usd"))
        partial_pnl = []
        for part in trade.get("partial_exits") or ():
            when = utc_stamp(part["time"])
            if not entered <= when <= closed:
                raise ValueError("部分平倉時間超出交易生命週期")
            amount = _number(part, "pnl_usd")
            partial_pnl.append(amount)
            settlements.append((when, amount))
        settlements.append((closed, net - math.fsum(partial_pnl)))

    balance = peak = drawdown = 0.0
    # Stable sort preserves ledger sequence and the order of partials within an M1.
    for _, amount in sorted(settlements, key=lambda step: step[0]):
        balance += amount
        peak = max(peak, balance)
        drawdown = max(drawdown, peak - balance)
    n = len(usd)
    return {
        "n_trades": n,
        "win_rate": sum(value > 0 for value in usd) / n if n else None,
        "expectancy_pips": math.fsum(pips) / n if n else None,
        "expectancy_usd": math.fsum(usd) / n if n else None,
        "max_drawdown_usd": drawdown,
        "cost_usd": math.fsum(costs),
    }


def compare(pipelines: list[dict]) -> dict:
    """Pure calculation. Each pipeline supplies id, enrollment start, latest_bar and trades."""
    rows = [{"id": item["id"], "symbol": item.get("symbol"), "start": item.get("start"),
             "latest_bar": item.get("latest_bar"), "metrics": None} for item in pipelines]
    reasons = []
    report = {"comparable": False, "start": None, "end": None, "days": None,
              "reasons": reasons, "rows": rows}
    if len({row["id"] for row in rows}) < 2:
        reasons.append("請選至少兩條不同的影子管道")
    starts, ends = [], []
    for item in pipelines:
        name = item["id"]
        if item.get("error"):
            reasons.append(f"{name} 無法讀取影子帳本")
        elif item.get("start") is None:
            reasons.append(f"{name} 尚無實際加入時間")
        elif item.get("latest_bar") is None:
            reasons.append(f"{name} 尚無已記錄行情")
        else:
            try:
                starts.append(utc_stamp(item["start"]))
                ends.append(utc_stamp(item["latest_bar"]))
            except (TypeError, ValueError, OverflowError):
                reasons.append(f"{name} 的帳本時間無效")
    if reasons:
        return report
    start, end = max(starts), min(ends)
    if end < start:
        reasons.append("所選管道沒有重疊的日曆時段")
        return report
    duration = end - start
    report.update(start=start.isoformat(), end=end.isoformat(), days=duration.total_seconds() / 86400)
    if duration < MINIMUM_DURATION:
        reasons.append("共同時段少於 14 天")
    for item, row in zip(pipelines, rows):
        try:
            row["metrics"] = _metrics(item["trades"], start, end)
        except (KeyError, TypeError, ValueError, OverflowError):
            reasons.append(f"{item['id']} 的成交時間、損益或成本資料不完整")
            continue
        if row["metrics"]["n_trades"] == 0:
            reasons.append(f"{item['id']} 在共同時段內沒有完整平倉交易")
    report["comparable"] = not reasons
    return report


def read_report(root: Path, names: list[str] | None = None) -> dict:
    """None selects all existing pipelines. An empty list reads the directory only."""
    available = pipeline_ids(root)
    selected = available if names is None else list(dict.fromkeys(names))
    if any(not isinstance(name, str) or not ID_RE.fullmatch(name) for name in selected):
        raise ValueError("影子管道代號無效")
    items = []
    for name in selected:
        try:
            items.append(read_pipeline(root, name, include_trades=True))
        except LedgerReadError as exc:
            items.append({"id": name, "error": str(exc)})
    return {"available": available, "selected": selected, **compare(items)}


def add_args(parser):
    parser.add_argument("pipelines", nargs="*", metavar="管道", help="選取管道代號，省略時比較全部")
    parser.add_argument("--json", action="store_true", dest="as_json", help="輸出 JSON")


def command(args, root: Path):
    report = read_report(root, args.pipelines or None)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        return
    print("可比較" if report["comparable"] else "不足以比較")
    for reason in report["reasons"]:
        print("  " + reason)
    if report["start"] is not None:
        print(f"共同時段（UTC） {report['start']} 至 {report['end']}")
    for row in report["rows"]:
        stats = row["metrics"]
        if stats is None:
            continue
        if stats["n_trades"] == 0:
            print(f"{row['id']}　0 筆完整平倉交易")
            continue
        print(f"{row['id']}　{stats['n_trades']} 筆　勝率 {stats['win_rate']:.1%}　"
              f"每筆期望 {stats['expectancy_pips']:.2f} 點／{stats['expectancy_usd']:.2f} 美元　"
              f"最大已實現回撤 {stats['max_drawdown_usd']:.2f} 美元　"
              f"總成本 {stats['cost_usd']:.2f} 美元")
