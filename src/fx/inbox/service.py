"""Connect the local materials index to the console and generation queue."""
from __future__ import annotations

import threading
import hashlib
import time
from pathlib import Path

from ..genflow import state as gstate
from . import dependencies, extract, packet, render, scan, score
from .claims import scrub
from .ingest import ReadError, SourceArchive, read_original
from .plan import PlanError, PlanManager
from .repair_queue import RepairQueue, UNAVAILABLE
from .store import KEY_RE, MARKS, STORE_NAME, Store


# 生成任務狀態 → 轉換結果。其餘未列出的狀態（含未知）一律視為進行中，不會被誤判成「失敗」或「完成」。
DONE_STATES = {"frozen"}
FAILED_STATES = {"sheet_failed", "impl_failed", "impl_blocked", "engine_gap", "review_failed", "review_mismatch", "review_unclear",
                 "skipped", "zero_trades", "interrupted", "cancelled", "error"}


def conversion_of(st):
    """流程狀態 dict（None＝任務不存在）→ {state, label, outcome}。"""
    if not isinstance(st, dict):
        return {"state": None, "label": "生成任務已不存在", "outcome": "missing"}
    state = st.get("state")
    label = gstate.label(st)
    if state == "interrupted" and st.get("recovery_hold"):
        return {"state": state, "label": label, "outcome": "waiting", "note": str(st.get("state_note") or "")[:600]}
    if state == "freezable" and gstate.review_freeze_issue(st):
        state, label = "review_failed", "抽查待核實"
    outcome = ("done" if state in DONE_STATES else "eliminated" if state == "eliminated"
               else "failed" if state in FAILED_STATES else "running")
    out = {"state": state, "label": label, "outcome": outcome}
    if state == "eliminated":
        out["note"] = str(st.get("state_note") or "")[:600]
    return out



def cot_trial_block(source_symbol: str, trial: str) -> str:
    """需 COT 的想法換品種：持倉數據綁的是原品種的合約，目標品種沒有對應綁定。"""
    return (f"這個想法要用 {source_symbol} 的 COT 持倉數據，{trial} 沒有對應的持倉數據，"
            f"不能生成 {trial} 版本（只按原品種 {source_symbol} 生成）")

class Inbox:
    def __init__(self, flow, *, directory: Path, plan_path: Path, admission_gate=None):
        self.directory = Path(directory).resolve()
        self.index_path = self.directory / "_索引.json"
        self.store = Store(flow.root / STORE_NAME)
        self.flow = flow
        self._scanning = threading.Lock()
        self._index = scan.read_index(self.index_path)
        if self._index is not None and self._index.get("parser_version") != scan.PARSER_VERSION:
            # Rebuild from the configured inbox only. Never trust paths from an obsolete index.
            self._index = scan.scan([self.directory], self.index_path)
        flow.inbox_source_resolver = self.resolve_source
        self.plan = PlanManager(flow, self.store, plan_path, self.source)
        queue_path = Path(plan_path).with_suffix(".repairs.json")
        self.repairs = RepairQueue(self, queue_path, admission_gate)

    def shutdown(self, *, timeout: float | None = None) -> bool:
        start = time.monotonic()
        stopped = self.repairs.shutdown(timeout=timeout)
        remaining = None if timeout is None else max(0, timeout - (time.monotonic() - start))
        return self.plan.shutdown(timeout=remaining) and stopped

    def install_revision(self, rep, raw, markdown, revision):
        """Called under the scan lock. Publish only after rechecking the representative and its rows."""
        from . import repair_source
        from .repair_document import RepairRefused

        dest = repair_source.publish(self.directory, rep, raw, markdown, revision)
        try:
            index = scan.scan([self.directory], prev=self._index)
            current = next((f for f in index["files"] if f["role"] == "rep" and f["rel"] == rep["rel"]), None)
            if (not current or current.get("repair") != revision
                    or repair_source.source_id(current) != repair_source.source_id(rep)):
                raise RepairRefused(repair_source.CHANGED)
            saved = self.store.read()["ideas"]
            changed = [i for i in index["ideas"] if i["path"] == rep["rel"] and i.get("repaired")]
            if not changed or any(packet.review_reason(i) for i in changed):
                raise RepairRefused("整理後仍有缺漏，請補齊原稿再掃描。")
            updated = [self._qualified_row(index, i, saved.get(i["key"], {})) for i in changed]
            ready = sum(bool(i["sampling_eligible"]) for i in updated)
            repair_source.read_input(self.directory, current)
            scan.write_index(self.index_path, index)
            self._index = index
        except Exception:
            for name in ("核對.json", "整理稿.md"):
                (dest / name).unlink(missing_ok=True)
            dest.rmdir()
            raise
        if ready:
            return f"已整理，{ready} 個想法已回到「可轉換」，等候你選擇生成。"
        if any(i["blocked"] for i in updated):
            return "原稿已核實，仍需外部數據。請在「全部」查看。"
        return "已整理，已導入的策略保留原狀。"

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
                  "complete", "n_questions", "elements", "dependency", "blocked", "generation_eligible")
        row = {key: idea[key] for key in fields}
        row["review_reason"] = packet.review_reason(idea)
        row["generation_eligible"] = bool(row["generation_eligible"] and not row["review_reason"])
        row.update(variants={sym: v["code"] for sym, v in (record.get("variants") or {}).items()
                             if isinstance(v, dict) and v.get("code") and v.get("imported_at")})
        row.update(mark=record.get("mark"), code=record.get("code") if record.get("imported_at") else None,
                   changed=bool(record.get("fingerprint") and record["fingerprint"] != idea["fingerprint"]),
                   sampling_eligible=row["generation_eligible"] and not record.get("imported_at"))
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
        with self.repairs.lock:
            index = self._index or {}
            states = self.repairs.states(index)
            repairs = self.repairs.snapshot()
        saved = self.store.read()
        records = saved["ideas"]
        cot_manifest = None
        try:
            from .cot_eligibility import load_manifest
            cot_manifest = load_manifest()
        except Exception:
            # An absent or invalid release manifest keeps every dependent item blocked.
            pass
        rows = []
        for idea in index.get("ideas", []):
            row = self._qualified_row(index, idea, records.get(idea["key"], {}), manifest=cot_manifest)
            if row["review_reason"] and idea["path"] in states:
                row["repair"] = states[idea["path"]]
                row["path"] = idea["path"]
            if idea.get("repaired"):
                row["repaired"] = True
            rows.append(row)
        # An incomplete packet may have no row to select at all.
        unparsed = [{"path": f["rel"], "reason": "無法讀取原稿" if f["kind"] == "error" else "未找到想法清單或正文"}
                    for f in index.get("files", ()) if f.get("kind") == "error"
                    or (f.get("role") == "rep" and not f.get("n_ideas"))]
        for f in unparsed:
            f["repair"] = states.get(f["path"], {"state": "unavailable", "message": UNAVAILABLE})
        self._conversions(rows)
        counts = dict(index.get("counts", {}))
        # Count files once per source group. Several ideas can share the same files.
        comparisons = [f.get("same_content") for f in index.get("files", ()) if f.get("role") == "dup"]
        if len(comparisons) == counts.get("duplicates") and all(type(value) is bool for value in comparisons):
            counts["same_text_as_rep"] = sum(comparisons)
            counts["different_text_from_rep"] = len(comparisons) - counts["same_text_as_rep"]
        counts["ideas_cot_blocked"] = sum(bool(row.get("blocked")) for row in rows)
        counts["ideas_generation_eligible"] = sum(bool(row.get("generation_eligible")) for row in rows)
        counts["ideas_sampling_eligible"] = sum(bool(row.get("sampling_eligible")) for row in rows)
        return {"scanned_at": index.get("scanned_at"), "counts": counts,
                "ideas": rows, "unparsed_sources": unparsed, "repairs": repairs,
                "marks": MARKS, "max_parallel": self.flow.cfg.max_parallel,
                "symbols": sorted(getattr(self.flow, "symbols", None) or {}),
                "screen_list": saved["screen_list"]}

    def summary(self):
        """Counts from the last inbox scan, without loading idea details or generation flows."""
        index = self._index or {}
        counts = index.get("counts") or {}
        return {"scanned_at": index.get("scanned_at"),
                "counts": {k: counts.get(k) for k in ("files", "groups", "duplicates", "ideas")}}

    def _idea(self, key):
        index = self._index or {}
        for idea in index.get("ideas", []):
            if idea["key"] == key:
                return index, idea
        raise KeyError(key)

    def _source(self, index, row):
        packet = index["packets"][row["sha"]]
        idea = next(idea for idea in packet["ideas"] if idea["id"] == row["idea_id"])
        manifest = None
        try:
            from .cot_eligibility import load_manifest
            manifest = load_manifest()
        except Exception:
            pass
        dependency = self._dependency(index, row, manifest=manifest)
        return {"text": render.render_source(packet, idea, video_id=row["video_id"], url=row["url"],
                                             version=row["version"], fingerprint=row["fingerprint"],
                                             preserve_pipes=bool(row.get("repaired"))),
                "symbol": row["symbol"], "fingerprint": row["fingerprint"], "path": row["path"],
                "title": row["name"] or row["title"],
                "dependency": dependency, "cot_binding": dependency.get("cot_binding")}

    @staticmethod
    def _dependency(index, row, *, manifest=None):
        packet = index["packets"][row["sha"]]
        idea = next(idea for idea in packet["ideas"] if idea["id"] == row["idea_id"])
        result = row.get("dependency") or dependencies.classify_idea(idea, packet)
        cot_required = result.get("label") == dependencies.COT_LABEL
        if result.get("blocked") is True and manifest is not None:
            from . import cot_eligibility
            result = cot_eligibility.apply_dependency(result, key=row["key"],
                fingerprint=row["fingerprint"], idea=idea, packet=packet, manifest=manifest)
        if result.get("eligibility_status") == "blocked_unverified" and manifest is not None:
            result = Inbox._explain_cot_block(result, (manifest.get("entries") or {}).get(row["key"]))
        # COT authorization covers only the COT leg. Keep author-required
        # retail positioning/sentiment as a separate exact-fingerprint gate.
        return Inbox._retail_gate(result, idea, packet, required=cot_required)

    CONNECTED_COT_MARKETS = frozenset({"EUR", "GOLD"})
    COT_MARKET_LABEL = {"EUR": "歐元", "GOLD": "黃金", "JPY": "日圓", "CAD": "加元", "CHF": "瑞郎",
                        "GBP": "英鎊", "NZD": "紐元", "AUD": "澳元"}

    @staticmethod
    def _explain_cot_block(result, entry):
        """把「需外部數據（COT）」細分成可行動的原因（控制台計劃 P0-7）。"""
        if not isinstance(entry, dict):
            return result
        markets = set(entry.get("market_candidates") or [])
        missing = sorted(markets - Inbox.CONNECTED_COT_MARKETS)
        names = "、".join(Inbox.COT_MARKET_LABEL.get(m, m) for m in missing)
        if missing:
            label, kind = f"需外部數據（COT：{names} 尚未接入）", "market_not_connected"
        elif markets:
            label, kind = "需外部數據（COT 欄位待逐鍵核實）", "fields_unverified"
        else:
            label, kind = "需外部數據（COT 未指明品種，待核實）", "market_unspecified"
        return {**result, "label": label, "cot_block_kind": kind, "cot_missing_markets": missing}

    @staticmethod
    def _retail_gate(result, idea, packet, *, required):
        # Remember the original COT dependency before an eligibility release
        # clears its label; release applies only to COT, not retail sentiment.
        if required:
            from . import retail_dependency
            retail_gate = retail_dependency.classify(idea, packet)
            if retail_gate is not None and retail_gate.get("blocked") is True:
                return retail_gate
        return result

    @staticmethod
    def _qualified_row(index, idea, record, *, manifest=None):
        row = Inbox._row(idea, record)
        dependency = Inbox._dependency(index, idea, manifest=manifest)
        was_cot_blocked = bool((idea.get("dependency") or {}).get("blocked"))
        eligible = (bool(idea.get("generation_eligible")) or was_cot_blocked)
        eligible = eligible and not row["review_reason"] and not bool(dependency.get("blocked"))
        row.update(dependency=dependency, blocked=bool(dependency.get("blocked")),
                   generation_eligible=eligible,
                   sampling_eligible=eligible and not bool(record.get("imported_at")))
        return row

    def source(self, key):
        index, row = self._idea(key)
        reason = packet.review_reason(row)
        if reason:
            return {"review_reason": reason}
        return self._source(index, row)

    def resolve_source(self, source_ref: dict) -> dict:
        """Resolve a Flow key through the server-owned index and revalidate its bytes."""
        if not isinstance(source_ref, dict):
            raise PlanError(400, "收件庫來源引用格式不對")
        key, expected = source_ref.get("key"), source_ref.get("fingerprint")
        try:
            index, row = self._idea(key)
        except (KeyError, TypeError):
            raise PlanError(404, "收件庫來源 key 不存在；請重新掃描") from None
        if not isinstance(expected, str) or expected != row.get("fingerprint"):
            raise PlanError(409, "收件庫來源 fingerprint 已變更；請重新掃描並確認想法")
        reason = packet.review_reason(row)
        if reason:
            raise PlanError(409, f"原稿待核實，{reason}")
        # 試跑品種：轉換計劃可指定在別的已接入品種上生成（2026-12-08 用戶：K 線驅動的想法可手動選品種試跑）。
        trial = source_ref.get("symbol")
        if trial in (None, "", row.get("symbol")):
            trial = None
        elif not isinstance(trial, str) or trial not in (getattr(self.flow, "symbols", None) or {}):
            raise PlanError(400, "試跑品種不是系統已接入的品種")
        group, idea_id = key.rsplit(":", 1)
        file_row = next((f for f in index.get("files", [])
                         if f.get("rel") == row.get("path") and f.get("role") == "rep"
                         and f.get("group") == group), None)
        if not file_row:
            raise PlanError(409, "收件庫索引缺少代表原檔；請重新掃描")
        original = Path(file_row.get("abs", ""))
        try:
            raw = read_original(self.directory, original)
        except ReadError as exc:
            raise PlanError(exc.status, str(exc)) from None

        blocks = extract.extract_bytes(raw, original.suffix)
        parsed_text = extract.blocks_to_text(blocks)
        normalized_sha = hashlib.sha256(parsed_text.encode("utf-8")).hexdigest()
        if normalized_sha != file_row.get("sha"):
            raise PlanError(409, "收件原檔內容已改變；請重新掃描")
        revision = None
        if row.get("repaired"):
            from .repair_source import load_revision
            try:
                saved = load_revision(self.directory, file_row, raw, blocks)
            except (ValueError, OSError, extract.ExtractError, RecursionError):
                saved = None
            if (not saved or saved[0] != file_row.get("repair")
                    or saved[0].get("markdown") != row.get("sha")):
                raise PlanError(409, "整理稿或原稿有變更，請重新掃描收件")
            revision, parsed = saved
        else:
            if normalized_sha != row.get("sha"):
                raise PlanError(409, "收件原檔內容已改變；請重新掃描")
            parsed = packet.parse(blocks)
        if not parsed.get("is_packet"):
            raise PlanError(409, "收件原檔已不再是有效交接包")
        video_id, _ = scan.file_video_id(original, parsed)
        if (video_id or f"doc-{normalized_sha[:10]}") != group:
            raise PlanError(409, "收件原檔的想法 key 已改變；請重新掃描")
        matches = [idea for idea in parsed.get("ideas", []) if idea.get("id") == idea_id]
        if len(matches) != 1:
            raise PlanError(409, "收件原檔找不到唯一想法；請重新掃描")
        idea = matches[0]
        if not packet.complete(parsed, idea):
            raise PlanError(409, "原稿未能完整解析，請先核實來源再生成")
        if scan.idea_fingerprint(parsed, idea) != expected:
            raise PlanError(409, "收件原檔想法 fingerprint 已改變；請重新掃描")

        archive = SourceArchive(self.flow.data_dir / "source_archive")
        receipt = archive.put(raw, filename=original.name)
        if revision:
            receipt["repair"] = revision
        cot = dependencies.classify_idea(idea, parsed)
        cot_required = cot.get("label") == dependencies.COT_LABEL
        if cot.get("blocked") is True:
            from . import cot_eligibility
            try:
                cot = cot_eligibility.apply_dependency(cot, key=key, fingerprint=expected,
                    idea=idea, packet=parsed, manifest=cot_eligibility.load_manifest())
            except cot_eligibility.CotEligibilityError:
                pass
        cot = self._retail_gate(cot, idea, parsed, required=cot_required)
        if cot.get("blocked") is True:
            raise PlanError(422, f"{cot.get('label') or dependencies.COT_LABEL}：{cot.get('reason') or '此想法依賴未接入的外部數據'}")
        if trial and cot_required:
            raise PlanError(422, cot_trial_block(row["symbol"], trial))
        source_text = None
        if parsed.get("material", {}).get("实际输入") == "我方自寫的策略測試說明。":
            source_text = render.render_user_authored_single_idea(parsed, idea)
        if source_text is None:
            source_text = render.render_source(parsed, idea, video_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}" if video_id else None,
                version=row.get("version"), fingerprint=expected, source_path=row.get("path", ""),
                preserve_pipes=bool(revision))
        timeframe = row.get("timeframe")
        timeframe_hint = timeframe if timeframe in {"M1", "M5", "M15", "H1", "H4", "D1"} else None
        return {"text": scrub(source_text), "symbol": trial or row["symbol"], "source_symbol": row["symbol"],
                "tf_hint": timeframe_hint,
                "fingerprint": expected, "path": row.get("path"), "title": row.get("name") or row["title"],
                "archive": receipt, "raw_sha256": receipt["sha256"],
                "normalized_sha256": normalized_sha, "version": row.get("version"), "cot": cot,
                "cot_binding": cot.get("cot_binding")}

    def detail(self, key):
        try:
            index, idea = self._idea(key)
        except KeyError:
            raise PlanError(404, "找不到這個策略想法") from None
        saved = self.store.read()["ideas"].get(key, {})
        detail = {key: idea[key] for key in ("url", "path", "version", "score_parts", "missing", "dups", "timeframe")}
        if packet.review_reason(idea):
            detail["repair"] = self.repairs.states(index).get(idea["path"])
        if idea.get("repaired"):
            detail["repaired"] = True
        original = index["packets"][idea["sha"]]
        item = next(i for i in original["ideas"] if i["id"] == idea["idea_id"])
        core = item.get("core", {})
        pairs = dict.fromkeys((a + b).upper() for a, b in score.FX_PAIR_RE.findall(idea.get("instruments", "")))
        if score.GOLD_RE.search(idea.get("instruments", "")):
            pairs["XAUUSD"] = None
        detail["source_check"] = {
            "idea_id": idea["idea_id"], "shared": bool(original.get("shared")),
            "parents": render.parent_ids(item, original),
            "description": scrub(core.get("一句话假设") or core.get("核心逻辑") or ""),
            "instruments": list(pairs), "rule_count": len(item.get("rules", [])),
            "counts": [{"name": label, "declared": original["counts"].get(k),
                        "parsed": (original.get("parsed_counts") or {}).get(k)}
                       for k, label in zip(packet.COUNT_KEYS, packet.COUNT_LABELS)],
        }
        manifest = None
        try:
            from .cot_eligibility import load_manifest
            manifest = load_manifest()
        except Exception:
            pass
        return {**self._qualified_row(index, idea, saved, manifest=manifest), **detail,
                "preview": self._source(index, idea)["text"]}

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
