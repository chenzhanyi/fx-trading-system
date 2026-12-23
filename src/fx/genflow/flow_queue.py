"""Queue lifecycle operations for generation tasks."""
from __future__ import annotations

import json
import logging
import os
import pathlib
from contextlib import contextmanager
from datetime import datetime, timezone

from .flow_support import facade_global


def _flow_error():
    return facade_global("FlowError")


# 控制台停止前排空期間不開始新的生成步驟；任務留在隊列，維護結束後自動接著跑。
ADMISSION_NOTE = "控制台維護中，這一步暫不開始；維護結束後自動繼續"
ADMISSION_RETRY_S = 5.0


class FlowQueueMixin:

    _background_slots = 0

    def _at_capacity(self):
        return len(self._running) + self._background_slots >= max(1, int(self.cfg.max_parallel))

    @contextmanager
    def background_slot(self):
        """Reserve spare capacity without registering a strategy or changing its lifecycle."""
        reserved = False
        if self._admission_allows():
            with self._cv:
                if not (self._stopping or self.paused or self._queue or self._at_capacity()):
                    self._background_slots += 1
                    reserved = True
        try:
            yield reserved
        finally:
            if reserved:
                with self._cv:
                    self._background_slots -= 1
                    self._cv.notify_all()

    # ── 控制台准入閘門 ──────────────────────────────────────
    def set_admission_check(self, check) -> None:
        """``check()`` → True 時才可開始新的一步（控制台傳入准入閘門的讀數）；None＝不設閘門。"""
        with self._cv:
            self._admission_check = check
            self._admission_retry_at = 0.0
            self._cv.notify_all()

    def admission_released(self) -> None:
        with self._cv:
            self._admission_retry_at = 0.0
            self._cv.notify_all()

    def _admission_allows(self) -> bool:
        check = getattr(self, "_admission_check", None)
        if check is None:
            return True
        try:
            return bool(check())
        except Exception:                                   # noqa: BLE001 - 讀不到閘門就當關閉
            return False

    def _admission_backoff(self) -> bool:
        """閘門剛拒絕過：短暫不取隊列，避免反覆讀閘門。調用者須持有 self._cv。"""
        return facade_global("time").monotonic() < getattr(self, "_admission_retry_at", 0.0)

    def _requeue_for_admission_locked(self, d, step):
        """閘門關閉時沒開始的一步放回隊首；狀態仍是排隊，取消時回到可續跑的「中斷」。調用者須持有 self._cv。"""
        st = facade_global('stt').read(d) or {}
        if not (st.get("state") == "queued" and st.get("queued_step") == step):
            # 鏈中途（上一步剛完成）：記下要續跑的一步，再按正常排隊落盤。
            st = facade_global('stt').update(d, last_step=step, running_step=None)
            self._enqueue_locked(d, step, {**st, "state": "interrupted", "state_note": ADMISSION_NOTE},
                                 plan_id=st.get("retry_plan_id"), note=ADMISSION_NOTE)
            self._queue.remove((d.name, step))
        else:
            self._active.add(d.name)
        self._queue.appendleft((d.name, step))
        self._admission_retry_at = facade_global("time").monotonic() + ADMISSION_RETRY_S
        self._cv.notify_all()

    def is_active(self, code: str) -> bool:
        with self._lock:
            return code in self._active

    def _enqueue_locked(self, d, step, st, *, plan_id=None, retry=False, manual_verify_range=None, note=None):
        """Persist the dispatch before making it visible to another worker."""
        if self._stopping:
            raise _flow_error()(409, "生成服務正在停止，請稍後再試")
        auto_note = note
        note = st.get("state_note") or ""
        fields = {}
        if manual_verify_range is not None:
            fields["manual_verify_range"] = manual_verify_range
        elif st.get("manual_verify_range") and (step != "verify" or st.get("repair_pending_verify")):
            fields["manual_verify_range"] = None
        if plan_id is not None or st.get("retry_plan_id") is not None:
            fields["retry_plan_id"] = plan_id
        if retry:
            fields["auto_retries"] = int(st.get("auto_retries") or 0) + 1
        facade_global('stt').update(
            d, state="queued", queued_step=step, queued_at=datetime.now(timezone.utc).isoformat(),
            running_step=None, handoff_step=None, resume_state=st.get("state"), resume_note=note,
            state_note=auto_note if auto_note else
            f"自動重試一次（上次：{note or facade_global('stt').label(st)}）" if retry else "", **fields)
        self._active.add(d.name)
        self._queue.append((d.name, step))
        self._cv.notify_all()

    def _enqueue(self, d: pathlib.Path, step: str, *, plan_id=None):
        with self._cv:
            if d.name in self._active:
                raise _flow_error()(409, f"{d.name} 已經在排隊或運行中")
            self._enqueue_locked(d, step, facade_global('stt').read(d) or {}, plan_id=plan_id)

    def start(self, codes, *, plan_id=None) -> dict:
        if not isinstance(codes, list) or not codes:
            raise _flow_error()(400, "沒有選擇任務")
        out = {}
        for c in codes:
            try:
                d = self.code_dir(c)
                with self._cv:
                    st = facade_global('stt').read(d) or {}
                    if c in self._active:
                        raise _flow_error()(409, f"{c} 已經在排隊或運行中")
                    if plan_id is not None and st.get("recovery_hold"):
                        raise _flow_error()(409, "請先在策略生成頁核實已中斷的步驟")
                    if self._cot_now_available(st):
                        self._resource_cot_task(d, st)
                        step = "sheet"
                    else:
                        step = self.next_step(st)
                    if step is None:
                        out[c] = {"ok": False, "error": f"「{facade_global('stt').label(st)}」狀態不能直接繼續"}
                        continue
                    self._enqueue(d, step, plan_id=plan_id)
                out[c] = {"ok": True, "step": step}
            except _flow_error() as e:
                out[c] = {"ok": False, "error": e.message}
            except Exception as e:  # A per-strategy failure must not abort the rest of a bulk start.
                out[c] = {"ok": False, "error": f"生成任務未能排入隊列：{e}"}
        return {"results": out}

    def rerun(self, code: str, step: str, *, review_revision: str | None = None) -> dict:
        d = self.code_dir(code)
        if step == "verify":
            from .sizing_review import file_stamp
            if not isinstance(review_revision, str) or len(review_revision) != 64:
                raise _flow_error()(409, "請先在策略詳情查看並確認倉位複審資料")
            st = facade_global('stt').read(d) or {}
            stamp = file_stamp(d, st)
            review = self._sizing_review(d, st)
            if not review or not review.get("revision"):
                raise _flow_error()(409, "這條任務目前不能按原規則單重新校驗，請重新查看詳情")
            if review_revision != review["revision"]:
                raise _flow_error()(409, "倉位複審資料已更新，請重新查看並確認")
            with self._cv:
                if d.name in self._active:
                    raise _flow_error()(409, "這條任務已在排隊或運行中")
                if file_stamp(d, st) != stamp or d.name in facade_global("superseded")():
                    raise _flow_error()(409, "倉位複審資料已更新，請重新查看並確認")
                self._enqueue_locked(d, step, st, manual_verify_range=review["range"])
            return {"ok": True, "step": step}
        st = facade_global('stt').read(d) or {}
        if step not in self.rerun_steps(st):
            raise _flow_error()(400, "現在不能重跑這一步")
        if step == "sheet" and self._cot_now_available(st):
            self._resource_cot_task(d, st)
        if st.get("ruling_mode") == "ai":
            # 用戶手動重跑＝想精調這一份：AI 自動推進的各項預算只在這裡歸零（自動流程裡從不清零）
            facade_global('stt').update(d, **facade_global("AI_BUDGET_RESET"))
        self._enqueue(d, step)
        return {"ok": True, "step": step}

    def cancel(self, codes) -> dict:
        if not isinstance(codes, list) or not codes:
            raise _flow_error()(400, "沒有選擇任務")
        out = {}
        for c in codes:
            try:
                d = self.code_dir(c)
            except _flow_error() as e:
                out[c] = {"ok": False, "error": e.message}
                continue
            with self._cv:
                queued = [x for x in self._queue if x[0] == c]
                if queued:
                    for x in queued:
                        self._queue.remove(x)
                    self._active.discard(c)
                    st = facade_global('stt').read(d) or {}
                    resume = st.get("resume_state") or "imported"
                    restore = {}
                    if st.get("manual_verify_range") and resume not in ("interrupted", "cancelled", "error"):
                        restore["manual_verify_range"] = None
                    facade_global('stt').update(d, state=resume, queued_step=None,
                               state_note=(st.get("resume_note") or "") + ("；" if st.get("resume_note") else "") + "已取消排隊",
                               **restore)
                    out[c] = {"ok": True, "was": "queued"}
                elif c in self._running:
                    self._running[c]["cancel"] = True
                    out[c] = {"ok": True, "was": "running"}
                else:
                    out[c] = {"ok": False, "error": "沒有在排隊或運行"}
        return {"results": out}

    def resume_queue(self) -> dict:
        with self._cv:
            self._clear_pause()
            self._cv.notify_all()
        return {"ok": True}

    def _restore_queue_pause(self):
        """先恢復根目錄自己的配額紀錄，再建立工作執行緒。已恢復的紀錄也要保留，以免舊計畫再次暫停。"""
        self._has_pause_record = False
        try:
            value = json.loads(self.pause_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            raise ValueError("無法讀取生成隊列的額度紀錄") from exc
        if (not isinstance(value, dict) or type(value.get("paused")) is not bool
                or type(value.get("count")) is not int or value["count"] < 0):
            raise ValueError("生成隊列的額度紀錄格式無效")
        self._has_pause_record = True
        self.pause_count = value["count"]
        if not value["paused"]:
            return
        parse_time = facade_global("_parse_time")
        if (value.get("provider") not in facade_global("PROVIDERS") or not isinstance(value.get("reason"), str)
                or not parse_time(value.get("since"))
                or value.get("agent") is not None and not isinstance(value["agent"], str)
                or value.get("auto_resume_at") is not None and not parse_time(value["auto_resume_at"])):
            raise ValueError("生成隊列的額度紀錄格式無效")
        self.paused = True
        self.pause_reason = value["reason"]
        self.pause_since = value["since"]
        self.pause_provider = value["provider"]
        self.pause_agent = value.get("agent")
        self._auto_resume_at = parse_time(value.get("auto_resume_at"))
        # 程序可能剛保存新工具設定就退出，尚未清除前一個工具的額度。
        if self.pause_agent:
            profile = self.agent_profiles.get(self.pause_agent)
            if self.pause_agent not in self.agent_roles.values() or not profile or profile["provider"] != self.pause_provider:
                self._clear_pause()
        elif self.pause_provider != self.provider:
            self._clear_pause()

    def _save_pause(self, paused):
        value = {"paused": paused, "count": self.pause_count}
        if paused:
            value.update(reason=self.pause_reason, since=self.pause_since, provider=self.pause_provider,
                         agent=self.pause_agent,
                         auto_resume_at=self._auto_resume_at.isoformat() if self._auto_resume_at else None)
        self.pause_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.pause_file.with_name(self.pause_file.name + ".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.pause_file)
        self._has_pause_record = True

    def _clear_pause(self):
        if self.paused:
            self._save_pause(False)
        self.paused, self.pause_reason, self.pause_since = False, "", None
        self.pause_provider, self.pause_agent = None, None
        self._auto_resume_at = None

    def _maybe_auto_resume(self) -> None:
        """額度暫停且錯誤信息寫明了重置時刻：過了重置時刻（加 2 分鐘）自動恢復隊列。
        沒有轉換計劃時也要能自己恢復（2026-11-23：直接排隊的任務暫停後空等 2 小時）。
        解析不出重置時刻就不自動恢復，等人或計劃處理。調用者須持有 self._cv。"""
        at = getattr(self, "_auto_resume_at", None)
        if self.paused and at is not None and not self._plan_controls_quota and datetime.now(timezone.utc) >= at:
            self._clear_pause()
            self._cv.notify_all()

    def set_plan_quota_control(self, active: bool):
        with self._cv:
            self._plan_controls_quota = active
            self._cv.notify_all()

    def pause(self, reason: str, since: str | None = None, *, provider: str | None = None,
              agent: str | None = None) -> None:
        """暫停隊列（額度用盡時由流程自己調；轉換計劃在平台重啟後用它恢復「額度用盡、等重置」的狀態）。"""
        with self._cv:
            if agent is not None:
                profile = self.agent_profiles.get(agent)
                if not profile or agent not in self.agent_roles.values() or profile["provider"] != provider:
                    return
            elif provider is not None and provider != self.provider:
                return
            if self.paused:
                return
            self.pause_count += 1
            self.paused, self.pause_reason = True, reason
            self.pause_since = since or facade_global('stt').now_iso()
            self.pause_provider, self.pause_agent = provider or self.provider, agent
            try:
                from ..inbox.plan import MARGIN, parse_reset
                reset = parse_reset(reason, facade_global("_parse_time")(self.pause_since))
            except Exception:                                   # noqa: BLE001 - 解析失敗就不自動恢復
                reset = None
            self._auto_resume_at = (reset + MARGIN) if reset else None
            self._save_pause(True)
            self._cv.notify_all()

    def _worker(self):
        from .worker_process import bind_owner
        bind_owner(getattr(self, "owner_fd", None))
        while True:
            with self._cv:
                while not self._stopping and (self.paused or not self._queue or self._admission_backoff()
                                              or self._at_capacity()):
                    self._cv.wait(timeout=1.0)
                    if not self._stopping:
                        self._maybe_auto_resume()
                if self._stopping:
                    return
                code, step = self._queue.popleft()
                self._running[code] = {"step": step, "cancel": False, "proc": None, "log_dir": None,
                                       "since": facade_global('stt').now_iso(), "provider": self.provider,
                                       "agent_roles": dict(self.agent_roles)}
            d = self.root / code
            error = None
            finished = False
            commit = None
            try:
                self._run_chain(code, step)
                finished = True
            except Exception as exc:                                # noqa: BLE001 - isolate this strategy
                error = exc
            finally:
                with self._cv:
                    run = self._running.pop(code)
                    self._active.discard(code)
                    held = run.get("admission_held")
                    if held and error is None:
                        finished = False                       # 這一步沒有開始：不自動推進、不重試
                        try:
                            if run["cancel"]:
                                facade_global('stt').update(d, state="cancelled", last_step=held, running_step=None,
                                                            queued_step=None, state_note="已取消，這一步沒有開始")
                            elif not self._stopping:           # 平台停止時保持原狀，重啟後 recover 從這一步續跑
                                self._requeue_for_admission_locked(d, held)
                        except Exception as exc:                # noqa: BLE001 - 落盤失敗按內部錯誤記錄
                            error = exc
                    if finished and not run["cancel"]:          # 用戶取消的不自動推進
                        try:
                            commit = self._ai_advance_locked(d)
                            if commit is None and not (d.name in self._active):
                                self._retry_locked(d, plan_id=None)
                        except Exception as exc:                    # retry persistence can fail too
                            error = exc
                    if error is not None:
                        try:
                            current = facade_global("stt").read(d) or {}
                            if current.get("state") == "running" and current.get("active_attempt"):
                                self._hold_interrupted(d, current, run["step"], f"記錄步驟結果出錯（{error}）")
                            else:
                                facade_global('stt').update(d, state="error", running_step=None, queued_step=None,
                                    last_step=run["step"], state_note=f"內部錯誤：{type(error).__name__}: {error}")
                        except Exception:
                            logging.getLogger(__name__).exception("無法記錄 %s 的生成錯誤 %s", code, error)
                    self._cv.notify_all()
            if commit and error is None:
                try:
                    self._commit(d, commit)
                except Exception:                                   # noqa: BLE001 - 提交失敗不影響狀態
                    logging.getLogger(__name__).exception("無法提交 %s 的淘汰狀態", code)

    def can_auto_retry(self, st: dict) -> bool:
        if not st.get("auto_retry") or st.get("state") not in facade_global("AUTO_RETRY_STATES"):
            return False
        if self.ai_autopilot_on(st):
            return False         # AI 補完模式的重試由自動推進統一計數（同一個 auto_retries），不重複排
        verified = st.get("verify")
        if isinstance(verified, dict) and verified.get("passed"):
            try:
                if self._verification_sizing_issue(self.code_dir(st.get("code")), st):
                    return False
            except _flow_error():
                return False
        lint = st.get("lint") or {}
        if st.get("repair_pending_verify") or (st["state"] == "sheet_failed" and
                                               (not isinstance(lint, dict) or lint.get("ok"))):
            return False
        try:
            return int(st.get("auto_retries") or 0) == 0
        except (TypeError, ValueError):
            return False

    def _auto_retry_due(self, code: str, *, state=None) -> bool:
        if self.paused:
            return False
        st = state if state is not None else facade_global('stt').read(self.root / code) or {}
        return self.can_auto_retry(st)

    def _retry_locked(self, d, *, plan_id):
        if self._stopping or d.name in self._active:
            return False
        st = facade_global('stt').read(d) or {}
        if st.get("retry_plan_id") != plan_id or not self._auto_retry_due(d.name, state=st):
            return False
        step = self.next_step(st)
        if not step:
            return False
        self._enqueue_locked(d, step, st, plan_id=plan_id, retry=True)
        return True

    def retry_plan_item(self, code: str, plan_id: str) -> bool:
        d = self.code_dir(code)
        with self._cv:
            return self._retry_locked(d, plan_id=plan_id)

    def wait_idle(self, timeout: float = 60) -> bool:
        """測試用：等隊列與運行都清空。"""
        t0 = facade_global("time").monotonic()
        while facade_global("time").monotonic() - t0 < timeout:
            with self._lock:
                if not self._queue and not self._running:
                    return True
            facade_global("time").sleep(0.05)
        return False

    def shutdown(self, *, timeout: float | None = None) -> bool:
        """停止取件；等當步收尾與所有執行緒退出後，外層才可交還根目錄租約。"""
        with self._cv:
            self._stopping = True
            self._cv.notify_all()
        deadline = None if timeout is None else facade_global("time").monotonic() + timeout
        for worker in self._threads:
            worker.join(None if deadline is None else max(0, deadline - facade_global("time").monotonic()))
        return not any(worker.is_alive() for worker in self._threads)

    def _run_chain(self, code: str, step: str):
        d = self.root / code
        while step:
            admitted = self._admission_allows()   # 每一步（AI 呼叫、校驗回測）開始前都問閘門；不持鎖讀檔
            with self._lock:
                run = self._running[code]
                run["step"] = step
                run["log_dir"] = None
                role = "sheet" if step in ("ruling", "tunable") else step
                agent = run["agent_roles"].get(role)
                profile = self.agent_profiles.get(agent, {})
                provider = profile.get("provider", run["provider"])
                if run["cancel"]:
                    state, note = "cancelled", "已取消，這一步沒有開始"
                elif self._stopping:
                    # 入隊或上一步的交接已落盤，這一步尚未開始，供下次原樣接手。
                    return
                elif self.paused and step not in ("freeze", "verify") and (
                    agent == self.pause_agent if self.pause_agent else provider == self.pause_provider
                ):
                    state, note = "quota", "隊列已暫停，這一步沒有開始"
                elif not admitted:
                    run["admission_held"] = step              # worker 收尾時放回隊列，不改成失敗或取消
                    return
                else:
                    state = None
                if state:
                    facade_global('stt').update(d, state=state, last_step=step, running_step=None, queued_step=None, state_note=note)
                    return
                task = facade_global('stt').update(d, state="running", running_step=step, queued_step=None, queued_at=None,
                                                  handoff_step=None, recovery_hold=False, last_step=step, state_note="")
            # A family can enter validation while a regeneration is paused or
            # waiting for a worker. Recheck before starting a paid generation step.
            if ((task.get("origin") or {}).get("regeneration_source") and step in ("sheet", "ruling", "impl", "review")
                    and not (d / "凍結.json").is_file()):
                from .regeneration import registered_copy_source
                try:
                    registered_copy_source(d, task, target=f"{code}:v1", data_dir=self.data_dir,
                                           max_bytes=self.cfg.upload_max_kb * 1024)
                except _flow_error() as exc:
                    facade_global('stt').update(d, state="error", running_step=None, state_note=exc.message)
                    return
            step = getattr(self, "_step_" + step)(d)
