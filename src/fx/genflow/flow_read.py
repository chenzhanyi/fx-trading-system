"""Read, display, and manual repair operations for generation tasks."""
from __future__ import annotations

import pathlib

from . import sizing_review
from .flow_support import facade_global


def _flow_error():
    return facade_global("FlowError")


class FlowReadMixin:
    @staticmethod
    def _cot_now_available(st: dict) -> bool:
        """當時因引擎缺 COT 而跳過、而此想法現已在 COT 資格清單核實（控制台計劃 P0-7）。"""
        if st.get("state") not in ("skipped", "error") or "COT" not in str(st.get("state_note") or ""):
            return False
        origin = st.get("origin") if isinstance(st.get("origin"), dict) else {}
        key = origin.get("key")
        if not key:
            return False
        try:
            from ..inbox.cot_eligibility import load_manifest
            entry = (load_manifest().get("entries") or {}).get(key) or {}
        except Exception:  # noqa: BLE001 - 讀不到清單就照原狀顯示
            return False
        return entry.get("status") == "verified"

    @staticmethod
    def effective_state(st: dict, code: str, superseded_map: dict | None = None):
        """對外顯示的有效狀態：(state, 抽查無效而改判, 取代記錄)。/api/gen 與投影共用。"""
        state = st.get("state")
        review_invalid = state == "freezable" and not FlowReadMixin._review_freeze_eligible(st)
        if review_invalid:
            state = "review_failed"
        if superseded_map is None:
            superseded_map = facade_global("superseded")()
        replaced = superseded_map.get(code)
        if replaced:
            state = "superseded"
        return state, review_invalid, replaced

    def display_state(self, st: dict, d: pathlib.Path, superseded_map: dict | None = None):
        """effective_state 再加一層：AI 補完模式停住、自動推進會接手的任務顯示為 ai_pending（不算等你處理或失敗）。"""
        state, review_invalid, replaced = self.effective_state(st, d.name, superseded_map)
        if not replaced and not review_invalid and state == st.get("state") and self.ai_will_advance(st, d):
            state = "ai_pending"
        return state, review_invalid, replaced

    @staticmethod
    def _question_counts(d: pathlib.Path) -> tuple[int, int]:
        questions = facade_global("qs").open_questions(d)
        return len(questions), sum(1 for q in questions if q["required"])

    def _row(self, d: pathlib.Path, superseded_map: dict | None = None, sizing_default=None, *, state=None) -> dict:
        st = (facade_global("stt").read(d) or {}) if state is None else state
        stored = st
        if st.get("state") == "freezable" and (current := self._confirmed_freeze(d, st)):
            st = {**st, **self._retained_version(st, current)}
        qn = qr = 0
        actions = self.actions(st)
        if st.get("state") in ("awaiting_ruling", "engine_gap") or actions["rule"]:
            qn, qr = self._question_counts(d)
        last = (st.get("steps") or [None])[-1] or {}
        lbl = facade_global("stt").label(st)
        note = st.get("state_note") or ""
        effective_state, review_invalid, replaced = self.display_state(st, d, superseded_map)
        if effective_state == "ai_pending":
            lbl = f"AI 自動處理中（{lbl}）"
        if review_invalid:
            lbl = "抽查待核實"
            note = "抽查含未核實或無效結論，請重新抽查；不能凍結"
        sizing_issue = None
        if effective_state == "freezable" and not actions["freeze"]:
            sizing_issue = self._verification_sizing_issue(d, st)
            lbl = "待人工重新校驗倉位" if sizing_issue else "凍結待核實"
            note = actions.get("freeze_issue") or note
        if effective_state == "awaiting_ruling":
            lbl = f"等裁定（{qn} 題，其中必答 {qr}）"
        if replaced:
            lbl = f"已被取代（→ {replaced.get('by')}）"
            note = replaced.get("basis") or note
        cot_now = self._cot_now_available(st)
        if cot_now:
            lbl = "可重新生成（COT 已接入）"
            note = (note + "；" if note else "") + "當時因缺 COT 跳過；此想法的 COT 條件現已核實，可「重跑規則單」重新生成"
        name = st.get("title")
        parsed_sheet = None
        try:
            from ..stratgen.sheet import parse
            if (d / "規則單.md").is_file():
                parsed_sheet = parse(d / "規則單.md")
                name = parsed_sheet.info_value("名稱") or name
        except Exception:
            pass
        row = {"code": d.name, "name": name, "symbol": st.get("symbol"), "state": effective_state,
                "state_label": lbl, "state_note": note, "updated": st.get("updated"),
                "created": st.get("created"), "last_step_seconds": last.get("seconds"),
                "last_step_label": facade_global("stt").STEPS.get(last.get("step"), ""), "zero_trades": self._verified_zero_trades(st),
                "auto_freeze": bool(st.get("auto_freeze")), "questions": qn, "required": qr,
                "ruling_mode": st.get("ruling_mode") or "manual",
                "ruling_mode_label": facade_global("stt").RULING_MODES.get(st.get("ruling_mode") or "manual"),
                "origin": st.get("origin"), "actions": actions}
        if effective_state == "zero_trades":
            row["sizing_review_candidate"] = self._sizing_review(d, st) is not None
        else:
            row["sizing_review_candidate"] = not replaced and (
                bool(sizing_issue)
                or sizing_review.list_hint(st, parsed_sheet, sizing_default, self.symbols.get(st.get("symbol"))))
        if effective_state != st.get("state"):
            row["stored_state"] = st.get("state")
        if st.get("state") == "interrupted" and st.get("recovery_hold"):
            row["recovery_hold"] = True
        if hasattr(self, "task_version"):
            row["_expected"] = self.task_version(stored)
        return row

    def list(self) -> dict:
        # superseded.yaml 可在服務外編輯，每次請求讀取一次。
        superseded_map = facade_global("superseded")()
        sizing_default = sizing_review.current_default()
        rows = [self._row(d, superseded_map, sizing_default) for d in facade_global("stt").list_dirs(self.root)]
        with self._lock:
            q = [c for c, _ in self._queue]
            running = {c: r["step"] for c, r in self._running.items()}
            provider = self.provider
            agent_roles = dict(self.agent_roles)
            paused, reason, since = self.paused, self.pause_reason, self.pause_since
            phases = {c: (r.get("phase"), r.get("phase_started")) for c, r in self._running.items() if r.get("phase")}
        for row in rows:
            phase = phases.get(row["code"])
            if phase:
                row["current_phase"], row["current_phase_started"] = phase
        profiles = {}
        for agent, profile in self.agent_profiles.items():
            profiles[agent] = {k: profile[k] for k in ("name", "provider", "model", "effort")}
            profiles[agent]["available"] = bool(self._resolve_provider(profile["provider"], profile["binary"]))
        return {"tasks": rows, "queue": {"paused": paused, "reason": reason, "since": since,
                                         "queued": q,
                                         "running": running, "max_parallel": self.cfg.max_parallel},
                "settings": {"provider": provider, "providers": facade_global("PROVIDERS"),
                             "agents": profiles, "agent_roles": agent_roles,
                             "model": self.cfg.codex_model if provider == "codex" else self.cfg.model,
                             "effort": self.cfg.codex_effort if provider == "codex" else self.cfg.effort,
                             "timeout_minutes": self.cfg.timeout_minutes,
                             "verify_timeout_minutes": self.cfg.verify_timeout_minutes,
                             "verify_range": [self.cfg.verify_start, self.cfg.verify_end],
                             "upload_max_kb": self.cfg.upload_max_kb, "upload_max_files": self.cfg.upload_max_files},
                "symbols": sorted(self.symbols)}

    def status_snapshot(self) -> dict:
        """頂欄輪詢只需要 list() 裡的有效狀態、待裁定題數與隊列設定。"""
        stt = facade_global("stt")
        superseded_map = facade_global("superseded")()
        tasks = []
        for directory in stt.list_dirs(self.root):
            state = stt.read(directory) or {}
            effective, _, _ = self.display_state(state, directory, superseded_map)
            row = {"state": effective}
            if state.get("state") == "interrupted" and state.get("recovery_hold"):
                row["recovery_hold"] = True
            if effective == "awaiting_ruling":
                row["questions"], row["required"] = self._question_counts(directory)
            tasks.append(row)
        with self._lock:
            queue = {"paused": self.paused, "reason": self.pause_reason, "max_parallel": self.cfg.max_parallel}
        return {"tasks": tasks, "queue": queue}

    def actions(self, st: dict) -> dict:
        s = st.get("state")
        nxt = self.next_step(st)
        can_freeze = s == "freezable" and self._review_freeze_eligible(st)
        freeze_issue = None
        if can_freeze:
            try:
                directory = self.code_dir(st.get("code"))
                freeze_issue = self._freeze_issue(directory, st)
                can_freeze = freeze_issue is None
            except _flow_error():
                can_freeze = False
        start_label = facade_global("stt").STEPS.get(nxt) if nxt else None
        if start_label and s == "interrupted" and st.get("recovery_hold"):
            start_label = "核實後重跑" + start_label
        return {"start": nxt, "start_label": start_label,
                "cancel": s in facade_global("stt").ACTIVE,
                "rule": s in ("awaiting_ruling", "engine_gap") or (s == "sheet_failed" and bool((st.get("lint") or {}).get("ok"))
                                                                   and bool((st.get("lint") or {}).get("open_questions"))),
                "supplement": s in facade_global("SUPPLEMENT_STATES"),
                "freeze": can_freeze,
                **({"freeze_issue": freeze_issue} if freeze_issue else {}),
                "rerun": self.rerun_steps(st),
                "screen_hint": f"python -m fx screen {st.get('code')}" if s == "frozen" else None}

    @staticmethod
    def _verified_zero_trades(st: dict) -> bool:
        ver = st.get("verify") or {}
        n = ver.get("n_trades")
        return ver.get("passed") is True and isinstance(n, (int, float)) and not isinstance(n, bool) and n == 0

    @staticmethod
    def _review_freeze_eligible(st: dict) -> bool:
        return facade_global("stt").review_freeze_issue(st) is None

    @staticmethod
    def next_step(st: dict) -> str | None:
        if st.get("state") == "interrupted" and st.get("recovery_hold"):
            step = st.get("last_step")
            return step if step in facade_global("stt").STEPS and not sizing_review.manual_retry_range(st) else None
        if st.get("repair_pending_verify"):
            return "verify"
        if st.get("repair_pending_impl"):
            return "impl"
        if sizing_review.manual_retry_range(st):
            return None  # Previous manual re-verification must be confirmed again in the detail panel.
        s = st.get("state")
        if s in ("imported", "sheet_failed"):
            return "sheet"
        if s == "impl_failed":
            return "impl"
        if s == "zero_trades":
            return "review" if facade_global("Flow")._verified_zero_trades(st) else "impl"
        if s == "review_failed":
            return "review"
        if s == "tunable_failed":
            return "tunable"
        if s in ("interrupted", "cancelled", "quota", "error"):
            return st.get("last_step") or "sheet"
        return None

    @staticmethod
    def rerun_steps(st: dict) -> list[str]:
        s = st.get("state")
        if s in facade_global("stt").ACTIVE or s == "frozen" or s == "imported":
            return []
        if s == "skipped":
            return ["sheet"]
        if s == "eliminated":           # 已淘汰：用戶想精調時可從任一步重跑（重跑會把自動推進的預算歸零）
            out = ["sheet"]
            if (st.get("lint") or {}).get("ok") or st.get("verify") or st.get("review"):
                out.append("impl")
            if (st.get("verify") or {}).get("passed"):
                out.append("review")
            return out
        out = []
        if (st.get("steps") or []):
            out.append("sheet")
        if s in ("review_mismatch", "review_unclear", "freezable", "impl_blocked", "zero_trades", "review_failed", "impl_failed"):
            out.append("impl")
        if s in ("review_mismatch", "review_unclear", "freezable"):
            out.append("review")
        return out

    def _sizing_review(self, d: pathlib.Path, st: dict) -> dict | None:
        eligible = sizing_review.candidate(st)
        legacy_zero = st.get("state") == "zero_trades"
        if legacy_zero:
            verify = st.get("verify")
            if (not isinstance(verify, dict) or not self._verified_zero_trades(st)
                    or not sizing_review.valid_range(verify.get("range"))):
                return None
        if not eligible and (legacy_zero or st.get("state") == "freezable"):
            eligible = bool(self._verification_sizing_issue(d, st))
        if not eligible or d.name in facade_global("superseded")():
            return None
        review = sizing_review.inspect(d, st)
        if legacy_zero and not (review and review.get("revision")):
            return None
        return review

    def detail(self, code: str) -> dict:
        d = self.code_dir(code)
        st = facade_global("stt").read(d) or {}
        row = self._row(d, state=st)
        row["sizing_review"] = self._sizing_review(d, st)
        sheet = (d / "規則單.md").read_text(encoding="utf-8") if (d / "規則單.md").is_file() else None
        steps = []
        for s in st.get("steps") or []:
            x = dict(s)
            ld = self.log_root / code / s.get("log", "") if s.get("log") else None
            progress_logs = [ld / "progress.txt", *sorted(ld.glob("*/progress.txt"))] if ld else []
            x["progress_tail"] = facade_global("_tail_many")(progress_logs, 60) if progress_logs else ""
            x["stderr_tail"] = facade_global("_tail")(ld / "stderr.txt", 20) if ld else ""
            x.pop("log", None)
            steps.append(x)
        with self._lock:
            run = self._running.get(code)
            live = None
            if run and run.get("log_dir"):
                progress_dirs = [facade_global("Path")(p) for p in (run.get("log_dirs") or [run["log_dir"]])]
                live = {"step": run["step"], **run["execution_info"],
                        "progress_tail": facade_global("_tail_many")([p / "progress.txt" for p in progress_dirs], 80),
                        "since": run.get("since")}
                row["current_phase"] = run.get("phase")
                row["current_phase_started"] = run.get("phase_started")
        review = st.get("review") or None
        report = None
        if review and review.get("report"):
            p = d / "抽查" / review["report"]
            if p.is_file():
                report = p.read_text(encoding="utf-8")[:200_000]
        return {**row, "sheet": sheet, "questions": facade_global("qs").open_questions(d) if row["actions"]["rule"] else [],
                "lint": st.get("lint"), "verify": st.get("verify"), "blocked_issues": st.get("blocked_issues") or [],
                "review": review, "report": report, "steps": steps, "live": live, "tf_hint": st.get("tf_hint"),
                "source_file": st.get("source_file"), "gap_questions": st.get("gap_questions") or []}
    def _repair_dir(self, code: str) -> Path:
        """Resolve a task for repair without accepting a symlinked task directory."""
        if not isinstance(code, str) or not facade_global("stt").CODE_RE.fullmatch(code):
            raise _flow_error()(400, "策略代號格式不對")
        raw = self.root / code
        if raw.is_symlink():
            raise _flow_error()(400, "策略目錄是符號鏈接，不能手動修改")
        d = raw.resolve()
        state_file = d / facade_global("stt").STATE_NAME
        if d.parent != self.root or state_file.is_symlink() or not state_file.is_file():
            raise _flow_error()(404, "找不到這條生成任務")
        return d

    @staticmethod
    def _repair_frozen_version(d: pathlib.Path, st: dict) -> dict:
        from ..stratgen.freeze import read_freeze
        fz = read_freeze(d)
        if isinstance(fz, dict) and fz.get("corrupt"):
            raise _flow_error()(409, "凍結記錄無法讀取，不能安全地手動修改")
        cur = (fz or {}).get("current") or {}
        if st.get("state") == "frozen" and not cur:
            raise _flow_error()(409, "任務標記為已凍結，但缺少凍結記錄")
        return cur

    @staticmethod
    def _repair_revision(d: pathlib.Path) -> str:
        h = facade_global("hashlib").sha256()
        for name in ("規則單.md", "strategy.py"):
            p = d / name
            if p.is_symlink():
                raise _flow_error()(400, f"{name} 是符號鏈接，不能手動修改")
            h.update(name.encode("utf-8") + b"\0")
            if p.exists():
                if not p.is_file():
                    raise _flow_error()(400, f"{name} 不是普通文件")
                if p.stat().st_size  > facade_global('COPY_MAX'):
                    raise _flow_error()(400, f"{name} 超過可手動修改的大小上限")
                h.update(b"1\0" + p.read_bytes())
            else:
                h.update(b"0\0")
            h.update(b"\0")
        return h.hexdigest()

    def repair_source(self, code: str) -> dict:
        d = self._repair_dir(code)
        with self._cv:
            st = facade_global("stt").read(d) or {}
            frozen = self._repair_frozen_version(d, st)
            files = {}
            for key, name in (("sheet", "規則單.md"), ("impl", "strategy.py")):
                p = d / name
                if p.is_symlink():
                    raise _flow_error()(400, f"{name} 是符號鏈接，不能手動修改")
                if p.is_file() and p.stat().st_size  > facade_global('COPY_MAX'):
                    raise _flow_error()(400, f"{name} 超過可手動修改的大小上限")
                try:
                    files[key] = p.read_text(encoding="utf-8") if p.is_file() else None
                except UnicodeDecodeError:
                    raise _flow_error()(400, f"{name} 不是 UTF-8 文本") from None
            frozen = self._repair_frozen_version(d, st)
            frozen_version = frozen.get("version")
            if frozen_version is not None and (d / "規則單.md").is_file():
                try:
                    from ..stratgen.sheet import parse
                    sheet = parse(d / "規則單.md")
                    if sheet.info_value("狀態") == "草稿" and \
                            int(sheet.info_value("版本") or 0) > int(frozen_version):
                        frozen_version = None
                except (ValueError, OSError):
                    pass
            result = {"files": files, "revision": self._repair_revision(d), "frozen_version": frozen_version}
            if hasattr(self, "task_version"):
                result["_expected"] = self.task_version(st)
            return result

    def save_repair(self, code: str, body) -> dict:
        if not isinstance(body, dict) or body.get("file") not in ("sheet", "impl"):
            raise _flow_error()(400, "請提供要修改的規則單或 strategy.py")
        text = body.get("text")
        if not isinstance(text, str):
            raise _flow_error()(400, "內容不是文本")
        try:
            nbytes = len(text.encode("utf-8"))
        except UnicodeEncodeError:
            raise _flow_error()(400, "內容不是有效的 UTF-8 文本") from None
        if nbytes  > facade_global('COPY_MAX'):
            raise _flow_error()(400, f"內容超過 {facade_global('COPY_MAX') // 1024} KB 上限")
        if not text.strip():
            raise _flow_error()(400, "內容不能為空")
        if "\x00" in text or any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text):
            raise _flow_error()(400, "內容不是純文本（含控制字符）")
        d = self._repair_dir(code)
        name = "規則單.md" if body["file"] == "sheet" else "strategy.py"
        with self._cv:
            if code in self._active:
                raise _flow_error()(409, "任務正在排隊或運行，請完成後再手動修改")
            st = facade_global("stt").read(d) or {}
            from ..stratgen.freeze import read_freeze
            frozen = (read_freeze(d) or {}).get("current") or {}
            revision = self._repair_revision(d)
            if not isinstance(body.get("revision"), str) or body["revision"] != revision:
                raise _flow_error()(409, "文件已被其他操作修改，請重新載入後再保存")
            if frozen and body.get("draft"):
                from .repair_archive import draft_sheet
                if body["file"] != "sheet":
                    raise _flow_error()(409, "凍結策略的第一筆草稿修改必須先修改規則單")
                try:
                    text = draft_sheet(d, (d / "規則單.md").read_text(encoding="utf-8"), text,
                                       int(frozen.get("version") or 0) + 1)
                except (ValueError, OSError) as e:
                    raise _flow_error()(409, str(e)) from None
            elif frozen:
                try:
                    from ..stratgen.sheet import parse
                    draft = parse(d / "規則單.md")
                    draft_status = draft.info_value("狀態") == "草稿" and \
                        int(draft.info_value("版本") or 0) > int(frozen.get("version") or 0)
                except (ValueError, OSError):
                    draft_status = False
                if not draft_status:
                    raise _flow_error()(409, "已凍結策略的第一筆修改必須以 draft:true 另存草稿")
            elif body.get("draft"):
                raise _flow_error()(409, "draft:true 只適用於已凍結策略")
            target = d / name
            if target.is_symlink():
                raise _flow_error()(400, f"{name} 是符號鏈接，不能手動修改")
            fd, tmp_name = facade_global("tempfile").mkstemp(prefix=f".{name}.", suffix=".tmp", dir=d)
            try:
                with facade_global("os").fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                    f.flush()
                    facade_global("os").fsync(f.fileno())
                facade_global("os").replace(tmp_name, target)
            finally:
                facade_global("Path")(tmp_name).unlink(missing_ok=True)
            lint = self.tools.lint(d)
            # A manual correction always requires the user to decide whether to freeze.
            st["auto_freeze"] = False
            st.pop("retry_plan_id", None)
            st["lint"] = lint
            old_ver = st.get("verify") or {}
            old_range = old_ver.get("range")
            if isinstance(old_range, list) and len(old_range) == 2:
                st["repair_verify_range"] = old_range
            st["verify"] = None
            st["review"] = None
            queued = False
            next_step = None
            if lint.get("ok") and lint.get("open_questions"):
                st["repair_pending_verify"] = False
                st["state"] = "awaiting_ruling"
                st["last_step"] = "sheet"
                st["state_note"] = f"手動修改後仍有 {len(lint['open_questions'])} 個未決問題，請先裁定"
                facade_global("stt").write(d, st)
            elif lint.get("ok"):
                has_code = (d / "strategy.py").is_file() and not (d / "strategy.py").is_symlink()
                if has_code:
                    next_step = "verify"
                elif lint.get("has_code") is False:
                    next_step = "impl"
                if next_step:
                    st["repair_pending_verify"] = has_code
                    st["repair_pending_impl"] = not has_code
                    facade_global("stt").write(d, st)
                    self._enqueue_locked(d, next_step, st)
                    queued = True
            else:
                st["repair_pending_verify"] = False
                st["repair_pending_impl"] = False
                st["state"] = "sheet_failed" if body["file"] == "sheet" else "impl_failed"
                st["last_step"] = body["file"]
                st["state_note"] = f"手動修改後 lint 有 {len(lint.get('errors') or [])} 個錯誤"
                facade_global("stt").write(d, st)
            return {"lint": lint, "queued": queued, "next_step": next_step,
                    "revision": self._repair_revision(d)}

