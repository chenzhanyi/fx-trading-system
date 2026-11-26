"""Queue lifecycle operations for generation tasks."""
from __future__ import annotations

import pathlib

from .flow_support import facade_global


def _flow_error():
    return facade_global("FlowError")


class FlowQueueMixin:

    def is_active(self, code: str) -> bool:
        with self._lock:
            return code in self._active

    def _enqueue(self, d: pathlib.Path, step: str):
        code = d.name
        with self._cv:
            if code in self._active:
                raise _flow_error()(409, f"{code} 已經在排隊或運行中")
            st = facade_global('stt').read(d) or {}
            facade_global('stt').update(d, state="queued", queued_step=step, resume_state=st.get("state"),
                       resume_note=st.get("state_note") or "", state_note="")
            self._active.add(code)
            self._queue.append((code, step))
            self._cv.notify_all()

    def start(self, codes) -> dict:
        if not isinstance(codes, list) or not codes:
            raise _flow_error()(400, "沒有選擇任務")
        out = {}
        for c in codes:
            try:
                d = self.code_dir(c)
                st = facade_global('stt').read(d) or {}
                if self._cot_now_available(st):          # 不論目前停在哪一步，都先補來源再從寫規則單重來
                    self._resource_cot_task(d, st)
                    step = "sheet"
                else:
                    step = self.next_step(st)
                if step is None:
                    out[c] = {"ok": False, "error": f"「{facade_global('stt').label(st)}」狀態不能直接繼續"}
                    continue
                self._enqueue(d, step)
                out[c] = {"ok": True, "step": step}
            except _flow_error() as e:
                out[c] = {"ok": False, "error": e.message}
        return {"results": out}

    def rerun(self, code: str, step: str) -> dict:
        d = self.code_dir(code)
        st = facade_global('stt').read(d) or {}
        if step not in self.rerun_steps(st):
            raise _flow_error()(400, "現在不能重跑這一步")
        if step == "sheet" and self._cot_now_available(st):
            self._resource_cot_task(d, st)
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
                    facade_global('stt').update(d, state=st.get("resume_state") or "imported", queued_step=None,
                               state_note=(st.get("resume_note") or "") + ("；" if st.get("resume_note") else "") + "已取消排隊")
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

    def _clear_pause(self):
        self.paused, self.pause_reason, self.pause_since = False, "", None
        self.pause_provider, self.pause_agent = None, None
        self._auto_resume_at = None

    def _maybe_auto_resume(self) -> None:
        """額度暫停且錯誤信息寫明了重置時刻：過了重置時刻（加 2 分鐘）自動恢復隊列。
        沒有轉換計劃時也要能自己恢復（2026-11-23：直接排隊的任務暫停後空等 2 小時）。
        解析不出重置時刻就不自動恢復，等人或計劃處理。調用者須持有 self._cv。"""
        at = getattr(self, "_auto_resume_at", None)
        if self.paused and at is not None:
            from datetime import datetime, timezone
            if datetime.now(timezone.utc) >= at:
                self._clear_pause()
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
                reset = parse_reset(reason)
            except Exception:                                   # noqa: BLE001 - 解析失敗就不自動恢復
                reset = None
            self._auto_resume_at = (reset + MARGIN) if reset else None
            self._cv.notify_all()

    def _worker(self):
        while True:
            with self._cv:
                while not self._stopping and (self.paused or not self._queue):
                    self._cv.wait(timeout=1.0)
                    self._maybe_auto_resume()
                if self._stopping:
                    return
                code, step = self._queue.popleft()
                self._running[code] = {"step": step, "cancel": False, "proc": None, "log_dir": None,
                                       "since": facade_global('stt').now_iso(), "provider": self.provider,
                                       "agent_roles": dict(self.agent_roles)}
            retry = False
            try:
                self._run_chain(code, step)
                retry = self._auto_retry_due(code)
            except Exception as e:                                  # noqa: BLE001 - 一條任務出錯不影響隊列
                try:
                    facade_global('stt').update(self.root / code, state="error", running_step=None,
                               state_note=f"內部錯誤：{type(e).__name__}: {e}")
                except OSError:
                    pass
            finally:
                with self._cv:
                    cancelled = bool((self._running.get(code) or {}).get("cancel"))
                    self._running.pop(code, None)
                    if retry and not cancelled and not self._stopping:
                        # 自動重試排到隊尾：失敗的任務不擋住後面的
                        d = self.root / code
                        st = facade_global('stt').read(d) or {}
                        nxt = self.next_step(st)
                        if nxt:
                            facade_global('stt').update(d, state="queued", queued_step=nxt, resume_state=st.get("state"),
                                                        resume_note=st.get("state_note") or "",
                                                        auto_retries=int(st.get("auto_retries") or 0) + 1,
                                                        state_note=f"自動重試一次（上次：{st.get('state_note') or facade_global('stt').label(st)}）")
                            self._queue.append((code, nxt))
                        else:
                            self._active.discard(code)
                    else:
                        self._active.discard(code)
                    self._cv.notify_all()

    def _auto_retry_due(self, code: str) -> bool:
        st = facade_global('stt').read(self.root / code) or {}
        if st.get("repair_pending_verify"):
            return False
        if st.get("state") == "sheet_failed" and (st.get("lint") or {}).get("ok"):
            return False                    # 格式沒錯、只是補完後仍有未決問題：重寫一遍也多半一樣，留給用戶
        return bool(st.get("auto_retry")) and st.get("state") in facade_global("AUTO_RETRY_STATES") and int(st.get("auto_retries") or 0) < 1 \
            and not self.paused

    def wait_idle(self, timeout: float = 60) -> bool:
        """測試用：等隊列與運行都清空。"""
        t0 = facade_global("time").monotonic()
        while facade_global("time").monotonic() - t0 < timeout:
            with self._lock:
                if not self._queue and not self._running:
                    return True
            facade_global("time").sleep(0.05)
        return False

    def shutdown(self, *, timeout: float = 0):
        with self._cv:
            self._stopping = True
            self._cv.notify_all()
        if timeout > 0:
            deadline = facade_global("time").monotonic() + timeout
            for worker in self._threads:
                worker.join(max(0, deadline - facade_global("time").monotonic()))

    def _run_chain(self, code: str, step: str):
        d = self.root / code
        while step:
            with self._lock:
                run = self._running[code]
                run["step"] = step
                run["log_dir"] = None
                role = "sheet" if step == "ruling" else step
                agent = run["agent_roles"].get(role)
                profile = self.agent_profiles.get(agent, {})
                provider = profile.get("provider", run["provider"])
                if run["cancel"]:
                    state, note = "cancelled", "已取消，這一步沒有開始"
                elif self._stopping:
                    state, note = "interrupted", "平台關閉，這一步沒有開始"
                elif self.paused and step not in ("freeze", "verify") and (
                    agent == self.pause_agent if self.pause_agent else provider == self.pause_provider
                ):
                    state, note = "quota", "隊列已暫停，這一步沒有開始"
                else:
                    state = None
                if state:
                    facade_global('stt').update(d, state=state, last_step=step, running_step=None, queued_step=None, state_note=note)
                    return
            facade_global('stt').update(d, state="running", running_step=step, queued_step=None, last_step=step, state_note="")
            step = getattr(self, "_step_" + step)(d)
