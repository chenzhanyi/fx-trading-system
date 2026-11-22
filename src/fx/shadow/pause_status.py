"""影子管道「為什麼暫停」的唯一來源：影子服務每輪寫的安全巡檢收條（shadow-work.json）。

菜單欄、系統頁、影子頁都從這裡取同一句話（控制台計劃 P0-4），不各自推斷。
只讀，不碰賬本。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

RECEIPT = Path(".cache") / "service-manager" / "services" / "shadow-work.json"
SPREAD_PREFIX = "等待 Real03 點差樣本："
_DAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}
_BUCKET = re.compile(r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)/(\d{2})\b")


def _read(project_root: Path) -> dict:
    try:
        data = json.loads((Path(project_root) / RECEIPT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _estimate(missing: list[tuple[int, int]], now: datetime) -> datetime | None:
    """每個缺的「星期/小時」桶（UTC）下一次出現後的那一小時結束，取最晚者。"""
    if not missing:
        return None
    base = now.replace(minute=0, second=0, microsecond=0)
    week_start = base - timedelta(days=base.weekday(), hours=base.hour)
    ends = []
    for day, hour in missing:
        at = week_start + timedelta(days=day, hours=hour)
        if at + timedelta(hours=1) <= now:
            at += timedelta(days=7)
        ends.append(at + timedelta(hours=1))
    return max(ends)


def summarize(receipt: dict, now: datetime | None = None) -> dict:
    """把收條整理成 {state, summary, detail, estimate_utc, by_pipeline}。"""
    now = now or datetime.now(timezone.utc)
    reasons = [str(item) for item in receipt.get("pending_reasons") or [] if item]
    if receipt.get("inspection_state") != "waiting" or not reasons:
        return {"state": receipt.get("inspection_state") or "unknown", "summary": None, "detail": None,
                "estimate_utc": None, "by_pipeline": {}}
    spread = next((r for r in reasons if r.startswith(SPREAD_PREFIX)), None)
    by_pipeline = {}
    for reason in reasons:
        name, sep, why = reason.partition("：")
        if sep and reason is not spread and not name.startswith("等待"):
            by_pipeline[name] = why
    summary = detail = estimate = None
    if spread:
        parts = []
        missing = set()
        for chunk in spread[len(SPREAD_PREFIX):].split("；"):
            symbol, _, rest = chunk.partition(" 缺 ")
            buckets = _BUCKET.findall(rest)
            missing.update((_DAYS[d], int(h)) for d, h in buckets)
            parts.append(f"{symbol} 缺 {len(buckets)} 個時段" if buckets else chunk)
        when = _estimate(sorted(missing), now)
        estimate = when.isoformat().replace("+00:00", "Z") if when else None
        summary = "等待點差樣本（" + "、".join(parts) + "）"
        detail = spread
    else:
        summary = "等待：" + reasons[0]
        detail = "；".join(reasons)
    return {"state": "waiting", "summary": summary, "detail": detail, "estimate_utc": estimate,
            "by_pipeline": by_pipeline}


def load(project_root: Path, now: datetime | None = None) -> dict:
    return summarize(_read(project_root), now)
