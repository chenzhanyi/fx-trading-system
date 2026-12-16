"""只讀工作站已回傳的寄件匣。固定上界，按實體行驗雜湊鏈，不隱藏重號或斷號。"""
from __future__ import annotations

import json
from pathlib import Path

from ..edge.outbox import GENESIS, SEG_RE, ChainBroken, check_record
from ..edge.pull_drill import read_object


class EvidenceError(ValueError):
    pass


def host_directory(edge_dir, host):
    from ..edge.package import WORKSTATION_RE
    if not isinstance(host, str) or not WORKSTATION_RE.fullmatch(host):
        raise EvidenceError("工作站代號不合法")
    return Path(edge_dir) / host


def cursor_at(path):
    cursor = read_object(path)
    if type(cursor.get("seq")) is not int or cursor["seq"] < 0 or not isinstance(cursor.get("h"), str):
        raise EvidenceError(f"{path.name} 缺少有效游標")
    return cursor


def records(host_dir, end, *, anchor=None):
    """驗到 end 的序號和雜湊。anchor 是暫停回執；未指定時容許舊段已依保留政策淘汰。"""
    directory = host_dir / "outbox"
    segment = (anchor or {}).get("segment")
    if segment is not None and not SEG_RE.fullmatch(segment):
        raise EvidenceError("暫停回執的分段名不合法")
    paths = sorted(p for p in directory.glob("outbox-*.jsonl")
                   if SEG_RE.fullmatch(p.name) and (segment is None or p.name >= segment))
    anchored = anchor is None or anchor["seq"] == 0
    last = (0, GENESIS) if anchor is not None else None
    bound = (end["seq"], end["h"])
    if bound == (0, GENESIS):
        return
    for path in paths:
        with path.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    if last == bound:
                        return
                    raise EvidenceError(f"{path.name} 在核對範圍內有未寫完的行")
                try:
                    rec = json.loads(line)
                    seq = rec["seq"]
                    if not anchored and seq < anchor["seq"]:
                        continue
                    if last == bound and seq > bound[0]:
                        return
                    check_record(rec)
                except (ChainBroken, ValueError, KeyError, TypeError) as exc:
                    raise EvidenceError(f"{path.name} 的鏡像行或雜湊無效") from exc
                if not anchored:
                    if (seq, rec["h"]) != (anchor["seq"], anchor["h"]):
                        raise EvidenceError("暫停前的游標接不上鏡像")
                    anchored = True
                else:
                    if last is None and seq == 1 and rec["prev"] != GENESIS:
                        raise EvidenceError("第一筆的前綴不符")
                    if last is not None and (seq != last[0] + 1 or rec["prev"] != last[1]):
                        raise EvidenceError(f"鏡像缺號、重號或前綴不同（{last[0]} → {seq}）")
                    if seq > bound[0] or (seq == bound[0] and rec["h"] != bound[1]):
                        raise EvidenceError("鏡像與核對尾號或尾筆雜湊不符")
                    yield rec
                last = (seq, rec["h"])
    if last != bound:
        raise EvidenceError(f"鏡像缺少截至第 {bound[0]} 筆的完整記錄")
