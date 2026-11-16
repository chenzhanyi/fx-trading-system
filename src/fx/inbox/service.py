"""Connect the local materials index to the console and generation queue."""
from __future__ import annotations

import threading
from pathlib import Path

from ..genflow import state as gstate
from . import render, scan
from .plan import PlanError, PlanManager
from .store import KEY_RE, MARKS, STORE_NAME, Store


# 生成任務狀態 → 轉換結果。其餘未列出的狀態（含未知）一律視為進行中，不會被誤判成「失敗」或「完成」。
DONE_STATES = {"frozen"}
FAILED_STATES = {"sheet_failed", "impl_failed", "impl_blocked", "engine_gap", "review_failed", "review_mismatch",
                 "skipped", "zero_trades", "interrupted", "cancelled", "error"}


def conversion_of(st):
    """流程狀態 dict（None＝任務不存在）→ {state, label, outcome}。"""
    if not isinstance(st, dict):
        return {"state": None, "label": "生成任務已不存在", "outcome": "missing"}
    state = st.get("state")
    label = gstate.label(st)
    if state == "freezable" and gstate.review_freeze_issue(st):
        state, label = "review_failed", "抽查待核實"
    outcome = "done" if state in DONE_STATES else "failed" if state in FAILED_STATES else "running"
    return {"state": state, "label": label, "outcome": outcome}


class Inbox:
    def __init__(self, flow, *, directory: Path, plan_path: Path):
        self.directory = Path(directory).resolve()
        self.index_path = self.directory / "_索引.json"
        self.store = Store(flow.root / STORE_NAME)
        self.flow = flow
        self._scanning = threading.Lock()
        self._index = scan.read_index(self.index_path)
        self.plan = PlanManager(flow, self.store, plan_path, self.source)

    def shutdown(self):
        self.plan.shutdown()

    def rescan(self):
        if not self._scanning.acquire(blocking=False):
            raise PlanError(409, "正在掃描收件")
        try:
            if not self.directory.is_dir():
                raise PlanError(404, "找不到收件目錄")
            self._index = scan.scan([self.directory], self.index_path, prev=self._index)
        finally:
            self._scanning.release()
        return self.list()

    @staticmethod
    def _row(idea, record):
        fields = ("key", "title", "name", "type", "symbol", "instrument", "score", "tags",
                  "complete", "n_questions", "elements")
        row = {key: idea[key] for key in fields}
        row.update(mark=record.get("mark"), code=record.get("code") if record.get("imported_at") else None,
                   changed=bool(record.get("fingerprint") and record["fingerprint"] != idea["fingerprint"]))
        return row

    def _conversions(self, rows):
        """每個有代號的想法讀一次流程狀態檔（只讀）；讀不到流程時不附 conversion。"""
        root = getattr(self.flow, "root", None)
        if root is None:
            return
        cache = {}
        for row in rows:
            code = row["code"]
            if not code:
                continue
            try:
                if code not in cache:
                    cache[code] = conversion_of(gstate.read(Path(root) / code))
                row["conversion"] = dict(cache[code])
            except Exception:
                continue

    def list(self):
        index = self._index or {}
        saved = self.store.read()
        records = saved["ideas"]
        rows = [self._row(idea, records.get(idea["key"], {})) for idea in index.get("ideas", [])]
        self._conversions(rows)
        return {"scanned_at": index.get("scanned_at"), "counts": index.get("counts", {}),
                "ideas": rows,
                "marks": MARKS, "max_parallel": self.flow.cfg.max_parallel,
                "screen_list": saved["screen_list"]}

    def _idea(self, key):
        index = self._index or {}
        for idea in index.get("ideas", []):
            if idea["key"] == key:
                return index, idea
        raise KeyError(key)

    @staticmethod
    def _source(index, row):
        packet = index["packets"][row["sha"]]
        idea = next(idea for idea in packet["ideas"] if idea["id"] == row["idea_id"])
        return {"text": render.render_source(packet, idea, video_id=row["video_id"], url=row["url"],
                                             version=row["version"], fingerprint=row["fingerprint"]),
                "symbol": row["symbol"], "fingerprint": row["fingerprint"], "path": row["path"],
                "title": row["name"] or row["title"]}

    def source(self, key):
        return self._source(*self._idea(key))

    def detail(self, key):
        try:
            index, idea = self._idea(key)
        except KeyError:
            raise PlanError(404, "找不到這個策略想法") from None
        saved = self.store.read()["ideas"].get(key, {})
        detail = {key: idea[key] for key in ("url", "path", "version", "score_parts", "missing", "dups", "timeframe")}
        return {**self._row(idea, saved), **detail, "preview": self._source(index, idea)["text"]}

    def _keys(self, keys):
        if not isinstance(keys, list) or not 1 <= len(keys) <= 1000:
            raise PlanError(400, "請選擇 1 至 1000 個策略想法")
        available = {idea["key"] for idea in (self._index or {}).get("ideas", [])}
        if any(not isinstance(key, str) or not KEY_RE.fullmatch(key) or key not in available for key in keys):
            raise PlanError(400, "選擇包含無效或已移除的想法，請重新整理")
        return list(dict.fromkeys(keys))

    def mark(self, keys, mark):
        if mark is not None and (not isinstance(mark, str) or mark not in MARKS):
            raise PlanError(400, "標記只能是要做、不做、待定或清除")
        return {"updated": self.store.set_marks(self._keys(keys), mark)}

    def create(self, keys, settings):
        return self.plan.create(self._keys(keys), settings)
