"""從已存紙上對照與網關帳本查核市價入場偏差，所有時刻使用 UTC。"""
from __future__ import annotations

import json
import math
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .paper_compare import _values_sha, row_key
from .risk_gate import REASON_TEXT


def _utc(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("時間缺少時區")
    return dt.astimezone(timezone.utc)


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def _account(login, server):
    if type(login) is int and login > 0 and isinstance(server, str) and server.strip():
        return login, server
    return None


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _copy_journal(source, dest):
    """隔離 SQLite 的 WAL/SHM 操作。複製期間有變即重試，避免拼接兩個版本。"""
    files = [(Path(str(source) + suffix), Path(str(dest) + suffix)) for suffix in ("", "-wal", "-journal")]
    for _ in range(3):
        before = [_stamp(p) for p, _ in files]
        if before[0] is None:
            raise ValueError("找不到指定的紙上帳本")
        try:
            for (path, copy), stat in zip(files, before):
                if stat:
                    shutil.copyfile(path, copy)
                else:
                    copy.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        if before == [_stamp(p) for p, _ in files]:
            return
    raise ValueError("複製期間帳本或 WAL 持續改變，未取得一致的唯讀副本")


@dataclass
class Event:
    id: int
    at: datetime
    kind: str
    data: dict
    owner: tuple | None
    confirmed: bool

    def ref(self):
        return {"id": self.id, "at_utc": self.at.isoformat(timespec="milliseconds")}

    def target_ref(self):
        book = self.data["book"]
        return {**self.ref(), "seq": book["seq"], "as_of_bar": book["as_of_bar"],
                "recorded_at": book.get("recorded_at"), "valid_until": book["valid_until"]}


def _events(db, pipeline, strategy, first, last):
    # 先還原範圍開始時的啟動設定與 EA 身份。只取該策略的動作以及可歸屬的帳戶環境。
    query = """
        SELECT id, at_utc, kind, data FROM events
        WHERE id >= COALESCE((SELECT MAX(id) FROM events
                              WHERE kind='gateway_start' AND strategy IS NULL AND at < ?), 0)
          AND at <= ?
          AND ((strategy=? AND kind IN ('target','plan','paper_decision','paper_fill'))
               OR (strategy IS NULL AND kind IN ('gateway_start','book','book_rejected','book_identity_ok',
                                                 'gate','risk_ready')))
        ORDER BY id
    """
    events = []
    owner = actual = None
    blocked = False
    for eid, at_utc, kind, raw in db.execute(query, (first.timestamp(), last.timestamp(), strategy)):
        data = json.loads(raw)
        at = _utc(at_utc)
        if kind == "gateway_start":
            cfg = data.get("account") or {}
            routed = (data.get("strategies") or {}).get(pipeline) == strategy and strategy in (data.get("paper") or [])
            owner = _account(cfg.get("login"), cfg.get("server")) if routed else None
            actual, blocked = None, False
        elif kind == "book":
            actual = _account((data.get("account") or {}).get("login"), data.get("server"))
        elif kind == "book_rejected":
            blocked = True
        elif kind == "book_identity_ok":
            blocked = False
        if first <= at <= last:
            events.append(Event(eid, at, kind, data, owner, owner is not None and actual == owner and not blocked))
    return events


def _matches_target(book, lane, pipeline, strategy):
    if book.get("pipeline") != pipeline or book.get("strategy_id") != strategy or book.get("status") != "ok":
        return None
    legs = [p for p in book.get("positions") or [] if p.get("leg_id") == lane["leg_id"]]
    if len(legs) != 1:
        return None
    leg = legs[0]
    if (leg.get("state", "open") != "open" or leg.get("side") != lane["side"]
            or _utc(leg["entry_time"]) != _utc(lane["entry_time"]) or leg.get("entry_price") != lane["entry_price"]
            or not leg.get("symbol") or type(book.get("seq")) is not int):
        return None
    return leg


def _matches_decision(data, strategy, lane, sym, seq):
    inputs = data.get("inputs") or {}
    action, intent = inputs.get("action") or {}, inputs.get("intent") or {}
    return (data.get("paper") is True and (inputs.get("strategy") or {}).get("id") == strategy
            and action.get("strategy") == strategy and action.get("action") == "open"
            and action.get("leg_id") == lane["leg_id"] and action.get("seq") == seq and action.get("sym") == sym
            and intent.get("direction") == lane["side"] and intent.get("symbol") == sym)


def _group(groups, key, event):
    if key not in groups:
        groups[key] = {"count": 0, "first": event.ref()}
    groups[key]["count"] += 1
    groups[key]["last"] = event.ref()


def _trace(item, row, events, pipeline, strategy, account, end):
    """先找到與報告價格、報價及身份相符的唯一成交，再往前核對同一段有效目標。"""
    lane = row["lane"]
    check = row["checks"]["exec_entry"]
    signal = _utc(lane["signal_bar"])
    entry = _utc(lane["entry_time"])
    price, paper = item["lane"]["price"], item["reference"]["paper_price"]
    quote = item["reference"]["quote"]
    if (row_key(entry, lane["side"], lane["seq"]) != item["trade"] or item["id"] != item["trade"] + "#exec_entry"
            or lane["side"] not in ("long", "short") or check["ok"] is not False or not _number(price)
            or not _number(paper) or not _number(quote["bid"]) or not _number(quote["ask"])
            or quote["bid"] > quote["ask"] or quote["ask" if lane["side"] == "long" else "bid"] != paper
            or check["lane"] != price or check["paper"] != paper or lane["entry_price"] != price
            or row["paper"]["entry_price"] != paper
            or not all(_number(check[k]) for k in ("diff_pips", "spread_pips", "allow_pips"))):
        raise ValueError("報告、逐筆明細或成交方向的數值不相符")
    window = [e for e in events if signal <= e.at <= end]
    fills = [e for e in window if e.kind == "paper_fill" and e.confirmed and (account is None or e.owner == account)
             and e.data.get("leg_id") == lane["leg_id"] and e.data.get("op") == "open"
             and e.data.get("action") == "open" and e.data.get("side") == lane["side"]
             and e.data.get("price") == paper and e.data.get("signal_price") == price and e.data.get("quote") == quote]
    if len(fills) != 1:
        raise ValueError(f"與帳戶、主倉及報價相符的市價入場有 {len(fills)} 筆，無法唯一歸屬")
    fill = fills[0]
    first_target = target = approved = None
    symbol = None
    reasons, observations = {}, {}
    rejected = 0
    for e in window:
        if e.id > fill.id:
            break
        if e.kind == "gateway_start":
            cfg = e.data.get("account") or {}
            if _account(cfg.get("login"), cfg.get("server")) != fill.owner:
                target = None
        if e.owner != fill.owner:
            # 其他帳戶、管道及模式的事件無法證明這筆交易的任何動作。
            continue
        d = e.data
        if e.kind == "target":
            book = d.get("book") or {}
            leg = _matches_target(book, lane, pipeline, strategy)
            if not leg:
                target = None
                if (first_target and book.get("status") == "ok" and book.get("pipeline") == pipeline
                        and book.get("strategy_id") == strategy):
                    raise ValueError("同一主倉在紙上入場前已離開有效目標，無法歸屬到原交易")
                continue
            as_of = _utc(book["as_of_bar"])
            if first_target and (as_of < signal or leg["symbol"] != symbol):
                raise ValueError("第一份目標與後續主倉的日期或品種未能連貫")
            if target and book["seq"] <= target.data["book"]["seq"] and book != target.data["book"]:
                raise ValueError("同管道的目標序號倒退或內容衝突")
            if not first_target and as_of == signal:
                first_target, symbol = e, leg["symbol"]
            if (first_target and e.confirmed and book.get("recorded_at")
                    and _utc(book["recorded_at"]) >= _utc(book["valid_until"])):
                _group(observations, "補錄時已過期的目標", e)
            target = e
            continue
        if not first_target or not target or not e.confirmed:
            continue
        book = target.data["book"]
        seq = book["seq"]
        valid = e.at < _utc(book["valid_until"])
        if e.kind == "plan" and d.get("paper") is True and d.get("seq") == seq and not valid:
            if d.get("dry") is True and any("目標已過期" in n for n in d.get("notes") or []):
                _group(observations, "目標過期而暫停新增動作", e)
        if e.kind == "gate" and valid and "沒有新鮮的 EA 持倉快照" in (d.get("reasons") or []):
            _group(observations, "沒有新鮮的 EA 持倉快照", e)
        if e.kind == "risk_ready" and d.get("why") == "gateway_start":
            _group(observations, "網關重啟後風控就緒", e)
        if e.kind == "paper_fill" and e.id != fill.id and d.get("op") in ("open", "trigger"):
            if d.get("leg_id") == lane["leg_id"]:
                raise ValueError("同一主倉在所選成交前另有紙上入場，無法唯一歸屬")
        if e.kind != "paper_decision" or not valid or not _matches_decision(d, strategy, lane, fill.data["sym"], seq):
            continue
        decision = d.get("decision") or {}
        if decision.get("accepted") is False:
            rejected += 1
            for reason in set(decision.get("reasons") or []):
                _group(reasons, reason, e)
        elif decision.get("accepted") is True and e.id == fill.data.get("risk_decision"):
            approved = e

    if (not first_target or not target or not approved or approved.id >= fill.id
            or target.data["book"]["seq"] != fill.data.get("seq")
            or approved.data["inputs"]["action"]["seq"] != fill.data["seq"]
            or fill.at >= _utc(target.data["book"]["valid_until"])
            or symbol != fill.data["sym"]):
        raise ValueError("欠缺對應的首份目標、有效成交目標或成交回指的同一筆放行決策")
    pip = (target.data["book"].get("risk_basis") or {}).get("pip_size")
    if pip is not None:
        if not _number(pip) or pip <= 0:
            raise ValueError("成交目標的點值有誤")
        gap, spread = abs(paper - price), quote["ask"] - quote["bid"]
        if (check["diff_pips"] != round(gap / pip, 3) or check["spread_pips"] != round(spread / pip, 3)
                or gap <= spread + check["allow_pips"] * pip + 1e-9):
            raise ValueError("依成交目標點值與當時報價核算的偏差或門檻不符")
    return {
        "account": {"login": fill.owner[0], "server": fill.owner[1]},
        "leg_id": lane["leg_id"], "signal_bar_utc": signal.isoformat(), "entry_utc": entry.isoformat(),
        "lane_price": price, "first_target": first_target.target_ref(),
        "rejected_decisions": rejected, "rejections": reasons, "observations": observations,
        "approved_decision": approved.ref(), "fill_target": target.target_ref(),
        "fill": {**fill.ref(), "price": paper, "quote": quote},
        "signal_to_fill_seconds": round((fill.at - signal).total_seconds(), 3),
        "diff_pips": check["diff_pips"], "spread_pips": check["spread_pips"], "allow_pips": check["allow_pips"],
    }


def inspect_evidence(report_path, journal, *, item_ids=(), account=None):
    """讀取指定報告及其逐筆檔。帳本事件以報告產生時間與該筆出場根為上界。"""
    path = Path(report_path)
    report = json.loads(path.read_text(encoding="utf-8"))
    if report.get("schema") != "fx.live_compare" or report.get("schema_version") != 1:
        raise ValueError("無法辨識紙上對照報告格式")
    if report.get("rows_file") != "trades.jsonl":
        raise ValueError("找不到標準逐筆明細檔")
    pipeline, strategy = report["pipeline"], report["strategy_id"]
    items = report["mismatches"]
    requested = set(item_ids)
    if requested - {m["id"] for m in items}:
        raise ValueError("指定的差異編號不在這份報告")
    selected = [m for m in items if m["id"] in requested] if requested else [
        m for m in items if m["check"] == "exec_entry" and not m["explained"]]
    cutoff = _utc(report["generated_at"])
    result = {"pipeline": pipeline, "strategy": strategy, "report_utc": report["generated_at"],
              "reported_unexplained": report["summary"]["unexplained"], "reported_pass": report["summary"]["pass"],
              "items": []}
    if not selected:
        return result
    keys = {m["trade"] for m in selected}
    rows = {}
    with (path.parent / "trades.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                row = json.loads(line)
                if row.get("key") in keys:
                    rows.setdefault(row["key"], []).append(row)
    # 讀取前後核對報告版本，避免排程在讀取逐筆檔時已經發布另一份報告。
    if json.loads(path.read_text(encoding="utf-8")) != report:
        raise ValueError("查核期間紙上對照報告已更新，請重新執行")
    work = []
    for m in selected:
        out = {"id": m["id"], "category": m["category"], "reported_explained": m["explained"],
               "values_sha256": _values_sha(m)}
        try:
            if m["check"] != "exec_entry":
                raise ValueError("此項目不屬於紙上市價入場偏差")
            matches = [r for r in rows.get(m["trade"], []) if m["id"] in r["mismatches"]]
            if len(matches) != 1:
                raise ValueError("報告與逐筆明細無法唯一配對")
            row = matches[0]
            allowance = (report["summary"].get("paper") or {}).get("exec_allow_pips")
            if allowance is not None and row["checks"]["exec_entry"]["allow_pips"] != allowance:
                raise ValueError("逐筆明細的執行容差與報告不同")
            start = _utc(row["lane"]["signal_bar"])
            end = min(_utc(row["lane"]["exit_bar"]), cutoff) if row["lane"]["exit_bar"] else cutoff
            if start < _utc(report["start_utc"]) or start > end:
                raise ValueError("逐筆明細的時段超出報告範圍")
            work.append((m, row, start, end, out))
        except (KeyError, TypeError, ValueError) as exc:
            out.update(status="證據不足", detail=str(exc))
        result["items"].append(out)
    if work:
        first, last = min(w[2] for w in work), max(w[3] for w in work)
        with tempfile.TemporaryDirectory(prefix="fx-paper-evidence-") as tmp:
            copy = Path(tmp) / "journal.sqlite"
            _copy_journal(Path(journal), copy)
            with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as db:
                events = _events(db, pipeline, strategy, first, last)
        for m, row, _, end, out in work:
            try:
                evidence = _trace(m, row, events, pipeline, strategy, account, end)
            except (KeyError, TypeError, ValueError) as exc:
                out.update(status="證據不足", detail=str(exc))
            else:
                out.update(status="已核對帳本事件", evidence=evidence)
    return result


def format_evidence(result):
    conclusion = "通過" if result["reported_pass"] else "未通過"
    lines = [f"{result['pipeline']}　原報告{conclusion}，未說明 {result['reported_unexplained']} 條。"]
    if not result["items"]:
        lines.append("沒有符合選取條件的紙上入場偏差。")
    for item in result["items"]:
        lines.append(f"{item['id']}　{item['status']}")
        if "evidence" not in item:
            lines.append("  " + item["detail"])
            continue
        ev = item["evidence"]
        hours, remainder = divmod(int(ev["signal_to_fill_seconds"]), 3600)
        minutes, seconds = divmod(remainder, 60)
        lines.append(f"  目標 #{ev['first_target']['id']}（seq {ev['first_target']['seq']}）起算，"
                     f"至成交目標 seq {ev['fill_target']['seq']}，"
                     f"訊號至成交 {hours} 小時 {minutes} 分 {seconds} 秒。")
        for reason, r in ev["rejections"].items():
            lines.append(f"  {REASON_TEXT.get(reason, reason)} {r['count']} 次"
                         f"（首筆 #{r['first']['id']}，末筆 #{r['last']['id']}）。")
        for what, obs in ev["observations"].items():
            lines.append(f"  期間記錄「{what}」{obs['count']} 次"
                         f"（首筆 #{obs['first']['id']}，末筆 #{obs['last']['id']}）。")
        lines.append(f"  #{ev['approved_decision']['id']} 放行，#{ev['fill']['id']} 於 {ev['fill']['at_utc']} 成交。"
                     f"引擎價 {ev['lane_price']}，紙上價 {ev['fill']['price']}，"
                     f"相差 {ev['diff_pips']} 點，門檻 {ev['spread_pips'] + ev['allow_pips']:.2f} 點。")
    return "\n".join(lines)
