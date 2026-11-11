"""策略生成的狀態機與任務隊列。

一個導入的思路 = 一條任務（以策略代號標識）。同時最多 max_parallel 條任務在跑，其餘排隊；同一策略同一時間只有一步在跑。
一條任務被取出後連續做下去（寫規則單 → 寫實現 → 抽查 → 〔自動凍結〕），直到停在需要用戶處理的狀態。
狀態只在文件裡；平台重啟時把運行中、排隊中的任務標為「中斷」，用戶可從那一步重跑。
"""
from __future__ import annotations

import collections
import json
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ..data.config import ROOT
from . import claude as cl
from . import prompts, questions as qs, sandbox, state as stt
from .tools import ProcTools, git_commit

COPY_MAX = 1_000_000
DEMO_DIR = ROOT / "strategies" / "ma_cross_demo"


@dataclass
class GenConfig:
    claude_bin: str = "claude"
    model: str = "opus"
    effort: str = "medium"
    max_parallel: int = 2
    timeout_minutes: float = 45
    max_output_mb: float = 20
    verify_start: str = "2017-01-01"
    verify_end: str = "2020-01-01"
    sample_n: int = 5
    upload_max_kb: int = 200
    upload_max_files: int = 20
    log_dir: str = ".cache/stratgen"
    system_prompt_mode: str = "append"
    env_passthrough: list = field(default_factory=list)
    os_sandbox: bool = True
    git_commit: bool = True

    @classmethod
    def from_settings(cls, st: dict | None) -> "GenConfig":
        st = dict(st or {})
        known = {k: st[k] for k in cls.__dataclass_fields__ if k in st and st[k] is not None}
        return cls(**known)


def resolve_claude(bin_: str) -> str | None:
    p = Path(bin_).expanduser()
    if p.is_absolute():
        return str(p) if p.is_file() else None
    found = shutil.which(bin_)
    if found:
        return found
    for c in (Path.home() / ".npm-global/bin" / bin_, Path("/opt/homebrew/bin") / bin_, Path("/usr/local/bin") / bin_,
              Path.home() / ".claude/local" / bin_):
        if c.is_file():
            return str(c)
    return None


def _safe_copy_text(src: Path, dst: Path) -> bool:
    """只拷普通文件（不跟符號鏈接）、大小有上限、必須是 UTF-8 文本。"""
    if src.is_symlink() or not src.is_file() or src.stat().st_size > COPY_MAX:
        return False
    data = src.read_bytes()
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dst)
    return True


def _copy_tree_files(src: Path, dst: Path, skip=lambda p: False):
    for p in sorted(Path(src).rglob("*")):
        if p.is_file() and not p.is_symlink() and "__pycache__" not in p.parts and not skip(p):
            q = Path(dst) / p.relative_to(src)
            q.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, q)


class FlowError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Flow:
    def __init__(self, strategies_dir: Path, *, cfg: GenConfig | None = None, tools=None, symbols: dict | None = None,
                 log_root: Path | None = None, ws_root: Path | None = None, reserved: set = frozenset(),
                 data_dir: Path | None = None, start_workers: bool = True, git: bool | None = None):
        from ..data import config
        self.root = Path(strategies_dir).resolve()
        self.cfg = cfg or GenConfig.from_settings(config.settings().get("gen"))
        self.symbols = symbols if symbols is not None else config.symbols()
        self.tools = tools or ProcTools(data_dir=data_dir)
        lr = Path(log_root) if log_root else Path(self.cfg.log_dir)
        self.log_root = (lr if lr.is_absolute() else ROOT / lr).resolve()
        self.ws_root = Path(ws_root or Path(tempfile.gettempdir()) / "fx-stratgen").resolve()
        self.reserved = set(reserved)
        self.git = self.cfg.git_commit if git is None else git
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._queue: collections.deque = collections.deque()       # (code, step)
        self._active: set[str] = set()                              # 排隊中或運行中的代號
        self._running: dict[str, dict] = {}                          # 代號 → {"step", "proc", "cancel"}
        self.paused = False
        self.pause_reason = ""
        self._stopping = False
        self.recover()
        self._threads = []
        if start_workers:
            for i in range(max(1, int(self.cfg.max_parallel))):
                t = threading.Thread(target=self._worker, daemon=True, name=f"genflow-{i}")
                t.start()
                self._threads.append(t)

    # ── 恢復 ─────────────────────────────────────────────
    def recover(self):
        for d in stt.list_dirs(self.root):
            st = stt.read(d) or {}
            if st.get("state") in stt.ACTIVE:
                step = st.get("running_step") or st.get("queued_step") or st.get("last_step")
                was = "運行中" if st.get("state") == "running" else "排隊中"
                stt.update(d, state="interrupted", last_step=step, running_step=None, queued_step=None,
                           state_note=f"平台重啟時這一步還在{was}，已中斷；可從「{stt.STEPS.get(step, step)}」重跑")

    # ── 路徑 ─────────────────────────────────────────────
    def code_dir(self, code: str) -> Path:
        if not isinstance(code, str) or not stt.CODE_RE.fullmatch(code):
            raise FlowError(400, "策略代號格式不對")
        d = (self.root / code).resolve()
        if d.parent != self.root or not (d / stt.STATE_NAME).is_file():
            raise FlowError(404, "找不到這條生成任務")
        return d

    # ── 導入 ─────────────────────────────────────────────
    def import_items(self, items, auto_freeze: bool = False) -> dict:
        if not isinstance(items, list) or not items:
            raise FlowError(400, "沒有要導入的內容")
        if len(items) > self.cfg.upload_max_files:
            raise FlowError(400, f"一次最多導入 {self.cfg.upload_max_files} 份")
        max_bytes = int(self.cfg.upload_max_kb) * 1024
        taken = {p.name for p in self.root.iterdir()} if self.root.is_dir() else set()
        taken |= self.reserved
        out = []
        for it in items:
            if not isinstance(it, dict):
                out.append({"ok": False, "error": "格式不對"})
                continue
            fname = it.get("filename") or ""
            if not isinstance(fname, str) or len(fname) > 200:
                out.append({"ok": False, "filename": "", "error": "文件名不對"})
                continue
            try:
                if fname and not fname.lower().endswith(stt.TEXT_SUFFIXES):
                    raise stt.ImportError_("只收 .md / .markdown / .txt 文本文件")
                text = stt.check_text(it.get("text"), max_bytes)
                code = it.get("code") or ""
                if not isinstance(code, str):
                    raise stt.ImportError_("代號格式不對")
                code = code.strip() or stt.code_from_filename(fname, taken)
                sym = it.get("symbol") or "EURUSD"
                if sym not in self.symbols:
                    raise stt.ImportError_(f"品種 {sym} 不在配置裡")
                tf = it.get("tf_hint") or None
                if tf is not None and tf not in ("M1", "M5", "M15", "H1", "H4", "D1"):
                    raise stt.ImportError_("判定週期提示只能是 M1、M5、M15、H1、H4、D1 或留空")
                self.root.mkdir(parents=True, exist_ok=True)
                d = stt.create(self.root, code=code, text=text, symbol=sym, tf_hint=tf,
                               auto_freeze=bool(it.get("auto_freeze", auto_freeze)), filename=fname or None,
                               reserved=self.reserved)
                taken.add(code)
                commit = self._commit(d, "導入思路說明")
                out.append({"ok": True, "filename": fname, "code": code, "commit": commit})
            except stt.ImportError_ as e:
                out.append({"ok": False, "filename": fname, "error": str(e)})
        return {"results": out}

    # ── 讀 ───────────────────────────────────────────────
    def _row(self, d: Path) -> dict:
        st = stt.read(d) or {}
        qn = qr = 0
        if st.get("state") in ("awaiting_ruling", "engine_gap"):
            q = qs.open_questions(d)
            qn, qr = len(q), sum(1 for x in q if x["required"])
        last = (st.get("steps") or [None])[-1] or {}
        lbl = stt.label(st)
        if st.get("state") == "awaiting_ruling":
            lbl = f"等裁定（{qn} 題，其中必答 {qr}）"
        name = st.get("title")
        try:
            from ..stratgen.sheet import parse
            if (d / "規則單.md").is_file():
                name = parse(d / "規則單.md").info_value("名稱") or name
        except Exception:
            pass
        return {"code": d.name, "name": name, "symbol": st.get("symbol"), "state": st.get("state"),
                "state_label": lbl, "state_note": st.get("state_note") or "", "updated": st.get("updated"),
                "created": st.get("created"), "last_step_seconds": last.get("seconds"),
                "last_step_label": stt.STEPS.get(last.get("step"), ""), "zero_trades": bool((st.get("verify") or {}).get("zero_trades")),
                "auto_freeze": bool(st.get("auto_freeze")), "questions": qn, "required": qr,
                "actions": self.actions(st)}

    def list(self) -> dict:
        rows = [self._row(d) for d in stt.list_dirs(self.root)]
        with self._lock:
            q = [c for c, _ in self._queue]
            running = {c: r["step"] for c, r in self._running.items()}
        return {"tasks": rows, "queue": {"paused": self.paused, "reason": self.pause_reason, "queued": q,
                                         "running": running, "max_parallel": self.cfg.max_parallel},
                "settings": {"model": self.cfg.model, "effort": self.cfg.effort, "timeout_minutes": self.cfg.timeout_minutes,
                             "verify_range": [self.cfg.verify_start, self.cfg.verify_end],
                             "upload_max_kb": self.cfg.upload_max_kb, "upload_max_files": self.cfg.upload_max_files},
                "symbols": sorted(self.symbols)}

    def actions(self, st: dict) -> dict:
        s = st.get("state")
        nxt = self.next_step(st)
        return {"start": nxt, "start_label": stt.STEPS.get(nxt) if nxt else None,
                "cancel": s in stt.ACTIVE,
                "rule": s in ("awaiting_ruling", "engine_gap"),
                "supplement": s in ("impl_blocked", "review_mismatch", "engine_gap", "impl_failed", "zero_trades"),
                "freeze": s == "freezable",
                "rerun": self.rerun_steps(st),
                "screen_hint": f"python -m fx screen {st.get('code')}" if s == "frozen" else None}

    @staticmethod
    def next_step(st: dict) -> str | None:
        s = st.get("state")
        if s in ("imported", "sheet_failed"):
            return "sheet"
        if s == "impl_failed":
            return "impl"
        if s in ("zero_trades", "review_failed"):
            return "review"
        if s in ("interrupted", "cancelled", "quota", "error"):
            return st.get("last_step") or "sheet"
        return None

    @staticmethod
    def rerun_steps(st: dict) -> list[str]:
        s = st.get("state")
        if s in stt.ACTIVE or s == "frozen" or s == "imported":
            return []
        out = []
        if (st.get("steps") or []):
            out.append("sheet")
        if s in ("review_mismatch", "freezable", "impl_blocked", "zero_trades", "review_failed", "impl_failed"):
            out.append("impl")
        if s in ("review_mismatch", "freezable"):
            out.append("review")
        return out

    def detail(self, code: str) -> dict:
        d = self.code_dir(code)
        st = stt.read(d) or {}
        row = self._row(d)
        sheet = (d / "規則單.md").read_text(encoding="utf-8") if (d / "規則單.md").is_file() else None
        steps = []
        for s in st.get("steps") or []:
            x = dict(s)
            ld = self.log_root / code / s.get("log", "") if s.get("log") else None
            x["progress_tail"] = _tail(ld / "progress.txt", 60) if ld else ""
            x["stderr_tail"] = _tail(ld / "stderr.txt", 20) if ld else ""
            x.pop("log", None)
            steps.append(x)
        with self._lock:
            run = self._running.get(code)
            live = None
            if run and run.get("log_dir"):
                live = {"step": run["step"], "progress_tail": _tail(Path(run["log_dir"]) / "progress.txt", 80),
                        "since": run.get("since")}
        review = st.get("review") or None
        report = None
        if review and review.get("report"):
            p = d / "抽查" / review["report"]
            if p.is_file():
                report = p.read_text(encoding="utf-8")[:200_000]
        return {**row, "sheet": sheet, "questions": qs.open_questions(d) if st.get("state") in ("awaiting_ruling", "engine_gap") else [],
                "lint": st.get("lint"), "verify": st.get("verify"), "blocked_issues": st.get("blocked_issues") or [],
                "review": review, "report": report, "steps": steps, "live": live, "tf_hint": st.get("tf_hint"),
                "source_file": st.get("source_file"), "gap_questions": st.get("gap_questions") or []}

    # ── 操作 ─────────────────────────────────────────────
    def _enqueue(self, d: Path, step: str):
        code = d.name
        with self._cv:
            if code in self._active:
                raise FlowError(409, f"{code} 已經在排隊或運行中")
            st = stt.read(d) or {}
            stt.update(d, state="queued", queued_step=step, resume_state=st.get("state"),
                       resume_note=st.get("state_note") or "", state_note="")
            self._active.add(code)
            self._queue.append((code, step))
            self._cv.notify_all()

    def start(self, codes) -> dict:
        if not isinstance(codes, list) or not codes:
            raise FlowError(400, "沒有選擇任務")
        out = {}
        for c in codes:
            try:
                d = self.code_dir(c)
                st = stt.read(d) or {}
                step = self.next_step(st)
                if step is None:
                    out[c] = {"ok": False, "error": f"「{stt.label(st)}」狀態不能直接繼續"}
                    continue
                self._enqueue(d, step)
                out[c] = {"ok": True, "step": step}
            except FlowError as e:
                out[c] = {"ok": False, "error": e.message}
        return {"results": out}

    def rerun(self, code: str, step: str) -> dict:
        d = self.code_dir(code)
        st = stt.read(d) or {}
        if step not in self.rerun_steps(st):
            raise FlowError(400, "現在不能重跑這一步")
        self._enqueue(d, step)
        return {"ok": True, "step": step}

    def cancel(self, codes) -> dict:
        if not isinstance(codes, list) or not codes:
            raise FlowError(400, "沒有選擇任務")
        out = {}
        for c in codes:
            try:
                d = self.code_dir(c)
            except FlowError as e:
                out[c] = {"ok": False, "error": e.message}
                continue
            with self._cv:
                queued = [x for x in self._queue if x[0] == c]
                if queued:
                    for x in queued:
                        self._queue.remove(x)
                    self._active.discard(c)
                    st = stt.read(d) or {}
                    stt.update(d, state=st.get("resume_state") or "imported", queued_step=None,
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
            self.paused, self.pause_reason = False, ""
            self._cv.notify_all()
        return {"ok": True}

    def submit_ruling(self, code: str, body: dict) -> dict:
        d = self.code_dir(code)
        if code in self._active:
            raise FlowError(409, "這個策略正在排隊或運行，不能作答")
        st = stt.read(d) or {}
        s = st.get("state")
        if not isinstance(body, dict):
            raise FlowError(400, "請求格式不對")
        supplement = body.get("supplement")
        if supplement is not None:
            if s not in ("impl_blocked", "review_mismatch", "engine_gap", "impl_failed", "zero_trades"):
                raise FlowError(400, "現在不需要補充裁定")
            if not isinstance(supplement, str) or not supplement.strip() or len(supplement) > qs.MAX_TEXT:
                raise FlowError(400, f"補充說明不能是空的，也不能超過 {qs.MAX_TEXT} 字")
            issues = st.get("blocked_issues") if s == "impl_blocked" else None
            text = qs.ruling_markdown([], {}, extra_issues=issues)
            text += "\n## 用戶補充說明\n\n" + "\n".join("> " + x for x in supplement.split("\n")) + "\n"
            f = qs.write_ruling(d, text)
            stt.update(d, pending_ruling=f.name, pending_extra="\n".join(f"- {x}" for x in (issues or [])) or None)
            self._commit(d, "保存用戶補充裁定")
            self._enqueue(d, "ruling")
            return {"ok": True, "file": f.name}
        if s not in ("awaiting_ruling", "engine_gap"):
            raise FlowError(400, "現在沒有等待裁定的問題")
        questions = qs.open_questions(d)
        try:
            answers = qs.check_answers(questions, body.get("answers"))
        except qs.RulingError as e:
            raise FlowError(400, str(e)) from None
        f = qs.write_ruling(d, qs.ruling_markdown(questions, answers))
        gaps = qs.gap_unresolved(questions, answers)
        if gaps:
            stt.update(d, state="engine_gap", gap_questions=gaps, last_step="ruling", pending_ruling=f.name,
                       state_note="這些要求引擎目前做不到，用戶選擇保留：" + "、".join(gaps))
            self._commit(d, "保存用戶裁定（引擎做不到，停下）")
            return {"ok": True, "file": f.name, "engine_gap": gaps}
        stt.update(d, pending_ruling=f.name, pending_extra=None, gap_questions=[])
        self._commit(d, "保存用戶裁定")
        self._enqueue(d, "ruling")
        return {"ok": True, "file": f.name}

    def request_freeze(self, code: str) -> dict:
        d = self.code_dir(code)
        st = stt.read(d) or {}
        if st.get("state") != "freezable":
            raise FlowError(400, "現在不能凍結")
        self._enqueue(d, "freeze")
        return {"ok": True}

    # ── 隊列 ─────────────────────────────────────────────
    def _worker(self):
        while True:
            with self._cv:
                while not self._stopping and (self.paused or not self._queue):
                    self._cv.wait(timeout=1.0)
                if self._stopping:
                    return
                code, step = self._queue.popleft()
                self._running[code] = {"step": step, "cancel": False, "proc": None, "log_dir": None, "since": stt.now_iso()}
            try:
                self._run_chain(code, step)
            except Exception as e:                                  # noqa: BLE001 - 一條任務出錯不影響隊列
                try:
                    stt.update(self.root / code, state="error", running_step=None,
                               state_note=f"內部錯誤：{type(e).__name__}: {e}")
                except OSError:
                    pass
            finally:
                with self._cv:
                    self._running.pop(code, None)
                    self._active.discard(code)
                    self._cv.notify_all()

    def wait_idle(self, timeout: float = 60) -> bool:
        """測試用：等隊列與運行都清空。"""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            with self._lock:
                if not self._queue and not self._running:
                    return True
            time.sleep(0.05)
        return False

    def shutdown(self):
        with self._cv:
            self._stopping = True
            for r in self._running.values():
                r["cancel"] = True
            self._cv.notify_all()

    def _run_chain(self, code: str, step: str):
        d = self.root / code
        while step:
            with self._lock:
                run = self._running[code]
                run["step"] = step
                if run["cancel"]:
                    break
            stt.update(d, state="running", running_step=step, queued_step=None, last_step=step, state_note="")
            step = getattr(self, "_step_" + step)(d)
            with self._lock:
                if self.paused or self._stopping:
                    if step:
                        stt.update(d, state="interrupted" if self._stopping else "quota", last_step=step,
                                   running_step=None, state_note="隊列已暫停，這一步沒有開始")
                    break

    # ── 每一步 ───────────────────────────────────────────
    def _new_step(self, d: Path, step: str) -> tuple[dict, Path]:
        st = stt.read(d) or {}
        n = len(st.get("steps") or []) + 1
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        rel = f"{n:02d}-{step}-{stamp}"
        rec = {"n": n, "step": step, "label": stt.STEPS[step], "started": stt.now_iso(), "finished": None,
               "seconds": None, "outcome": None, "message": "", "log": rel}
        log_dir = self.log_root / d.name / rel
        log_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if d.name in self._running:
                self._running[d.name]["log_dir"] = str(log_dir)
        return rec, log_dir

    def _finish_step(self, d: Path, rec: dict, *, state: str, note: str, **extra) -> None:
        rec["finished"] = stt.now_iso()
        t0 = datetime.fromisoformat(rec["started"])
        rec["seconds"] = round((datetime.fromisoformat(rec["finished"]) - t0).total_seconds(), 1)
        rec["message"] = note
        with stt.lock_for(d):
            st = stt.read(d) or {}
            st["steps"] = (st.get("steps") or []) + [rec]
            st.update({"state": state, "state_note": note, "running_step": None, **extra})
            stt.write(d, st)
        rec["commit"] = self._commit(d, f"{stt.STEPS[rec['step']]}：{stt.STATE_LABEL.get(state, state)}")

    def _commit(self, d: Path, what: str) -> str:
        if not self.git:
            return "未提交（設置關閉）"
        return git_commit(d, f"策略生成 {d.name}：{what}")

    def _fail_claude(self, d: Path, rec: dict, res: cl.RunResult, step: str):
        state = {"quota": "quota", "timeout": "error", "too_big": "error", "cancelled": "cancelled"}.get(res.outcome, "error")
        if res.outcome == "quota":
            with self._cv:
                self.paused, self.pause_reason = True, res.message
        self._finish_step(d, rec, state=state, note=res.message or "Claude Code 運行失敗",
                          last_step=step)
        return None

    def _usage(self, rec: dict, res: cl.RunResult):
        rec.update(outcome=res.outcome, usage=res.usage or {}, cost_usd=res.cost_usd, num_turns=res.num_turns,
                   claude_seconds=res.duration_s, denials=len(res.denials or []))

    # 工作目錄與調用
    def _prepare(self, d: Path, step: str, log_dir: Path) -> tuple[Path, Path]:
        self.ws_root.mkdir(parents=True, exist_ok=True)
        base = Path(tempfile.mkdtemp(prefix=f"{d.name}-{step}-", dir=self.ws_root))
        ws = base / "ws"
        (ws / "strategies" / d.name).mkdir(parents=True)
        return base, ws

    def _call(self, d: Path, role: str, step: str, task: str, base: Path, ws: Path, log_dir: Path,
              allow: list[str], profile_text: str | None, isolated: bool = False) -> cl.RunResult:
        code = d.name
        claude_bin = resolve_claude(self.cfg.claude_bin)
        if not claude_bin:
            return cl.RunResult(rc=None, outcome="no_start", message=f"找不到 Claude Code 命令行（設置裡是 {self.cfg.claude_bin}）")
        bin_dir = base / "bin"
        bin_dir.mkdir(exist_ok=True)
        if self.cfg.os_sandbox and profile_text is not None:
            try:
                sandbox.write_shim(bin_dir, profile_text, isolated=isolated, node=sandbox.find_node())
            except sandbox.SandboxUnavailable as e:
                return cl.RunResult(rc=None, outcome="no_start", message=str(e))
            (log_dir / "sandbox.sb").write_text(profile_text, encoding="utf-8")
        else:
            node = sandbox.find_node()
            if node and not (bin_dir / "node").exists():
                os.symlink(node, bin_dir / "node")
        spec = cl.RoleSpec(role=role, allow=allow, deny=self.deny_rules(), system_prompt=prompts.system_prompt(role),
                           task_prompt=task)
        settings_path = log_dir / "claude-settings.json"
        settings_path.write_text(json.dumps(cl.permission_settings(spec), ensure_ascii=False, indent=1), encoding="utf-8")
        argv = cl.build_argv(claude_bin, spec, settings_path, model=self.cfg.model, effort=self.cfg.effort,
                             system_prompt_mode=self.cfg.system_prompt_mode)
        env = cl.role_env(bin_dir, strategies_dir=ws / "strategies", passthrough=self.cfg.env_passthrough)
        (log_dir / "argv.json").write_text(json.dumps({"argv": argv, "cwd": str(ws), "env_keys": sorted(env)},
                                                      ensure_ascii=False, indent=1), encoding="utf-8")
        (log_dir / "task.md").write_text(task, encoding="utf-8")

        def on_start(p):
            with self._lock:
                if code in self._running:
                    self._running[code]["proc"] = p

        def cancelled():
            with self._lock:
                r = self._running.get(code)
                return bool(r and r["cancel"])

        return cl.run(argv, cwd=ws, env=env, log_dir=log_dir, timeout_s=float(self.cfg.timeout_minutes) * 60,
                      max_output_bytes=int(float(self.cfg.max_output_mb) * 1024 * 1024), on_start=on_start,
                      cancelled=cancelled)

    def deny_rules(self) -> list[str]:
        """縱深防護：工作目錄以外本來就讀不到，這裡再點名拒絕一次敏感位置與聯網、git。"""
        home = Path.home()
        repo = ROOT
        paths = [repo, home / ".ssh", home / ".claude", home / ".aws", home / "forex-modules",
                 home / "Documents" / "外汇量化交易", home / "Documents" / "mt4 脚本"]
        out = ["Read(**/.env)", "Edit(**/.env)", "Read(**/.env.*)", "WebFetch", "WebSearch",
               "Bash(curl:*)", "Bash(wget:*)", "Bash(git:*)", "Bash(ssh:*)", "Bash(scp:*)", "Bash(nc:*)",
               "Bash(open:*)", "Bash(osascript:*)", "Bash(security:*)"]
        for p in paths:
            out += [f"Read(/{p.as_posix()}/**)", f"Edit(/{p.as_posix()}/**)"]
        return out

    def _ws_common_docs(self, ws: Path):
        (ws / "docs" / "策略生成").mkdir(parents=True, exist_ok=True)
        for f in (prompts.TEMPLATE_DOC, prompts.PROMPT_DOC):
            shutil.copyfile(f, ws / "docs" / "策略生成" / f.name)

    def _cleanup(self, base: Path):
        shutil.rmtree(base, ignore_errors=True)

    # 角色一：寫規則單、併入裁定
    def _role1(self, d: Path, step: str, task_fn) -> str | None:
        code = d.name
        rec, log_dir = self._new_step(d, step)
        base, ws = self._prepare(d, step, log_dir)
        try:
            wd = ws / "strategies" / code
            _copy_tree_files(d / stt.SOURCE_DIR, wd / stt.SOURCE_DIR)
            if (d / "規則單.md").is_file():
                shutil.copyfile(d / "規則單.md", wd / "規則單.md")
            self._ws_common_docs(ws)
            (ws / "config").mkdir()
            shutil.copyfile(ROOT / "config" / "symbols.yaml", ws / "config" / "symbols.yaml")
            before = {p.name for p in (d / stt.SOURCE_DIR).iterdir()} if (d / stt.SOURCE_DIR).is_dir() else set()
            task = task_fn(sorted(before))
            allow = [f"Edit(strategies/{code}/規則單.md)", f"Edit(strategies/{code}/來源/**)",
                     f"Bash(python -m fx strategy lint {code})", f"Bash(python -m fx strategy lint {code} --json)"]
            prof = sandbox.tool_profile(ws, with_data=False) if self.cfg.os_sandbox else None
            res = self._call(d, "sheet", step, task, base, ws, log_dir, allow, prof)
            self._usage(rec, res)
            if res.outcome != "ok":
                return self._fail_claude(d, rec, res, step)
            notes = []
            if not _safe_copy_text(wd / "規則單.md", d / "規則單.md"):
                self._finish_step(d, rec, state="sheet_failed", note="沒有產出規則單（或文件不是文本）",
                                  last_step="sheet" if step == "sheet" else step)
                return None
            src_ws = wd / stt.SOURCE_DIR
            if src_ws.is_dir():
                for p in sorted(src_ws.iterdir()):
                    if p.name in before:
                        if p.is_file() and (d / stt.SOURCE_DIR / p.name).is_file() and \
                                p.read_bytes() != (d / stt.SOURCE_DIR / p.name).read_bytes():
                            notes.append(f"代理改動了已有的來源文件 {p.name}，已忽略（來源只增不改）")
                        continue
                    if p.name.startswith((".", "裁定", "01-原始說明")) or len(p.name) > 120 or not p.is_file():
                        notes.append(f"代理新增的 {p.name} 不收（文件名保留給用戶的原文和裁定）")
                        continue
                    if _safe_copy_text(p, d / stt.SOURCE_DIR / p.name):
                        notes.append(f"新增來源整理文件 {p.name}")
            return self._judge_sheet(d, rec, step, notes)
        finally:
            self._cleanup(base)

    def _judge_sheet(self, d: Path, rec: dict, step: str, notes: list[str]) -> str | None:
        lint = self.tools.lint(d)
        extra = ("；" + "；".join(notes)) if notes else ""
        if not lint["ok"]:
            self._finish_step(d, rec, state="sheet_failed", note=f"規則單有 {len(lint['errors'])} 個錯誤{extra}",
                              lint=lint, last_step="sheet")
            return None
        if lint["open_questions"]:
            lv = lint["question_levels"] or {}
            self._finish_step(d, rec, state="awaiting_ruling",
                              note=f"未決問題 {len(lint['open_questions'])} 個，其中必答 {len(lv.get('必答', []))} 個{extra}",
                              lint=lint, last_step=step)
            return None
        self._finish_step(d, rec, state="running", note=f"規則單通過，沒有未決問題{extra}", lint=lint,
                          last_step="impl", running_step="impl")
        return "impl"

    def _step_sheet(self, d: Path):
        st = stt.read(d) or {}
        st_lint = st.get("lint") or {}
        errs = st_lint.get("errors") if (d / "規則單.md").is_file() and st_lint and not st_lint.get("ok") else None
        return self._role1(d, "sheet", lambda srcs: prompts.task_sheet(d.name, st.get("symbol") or "EURUSD",
                                                                         st.get("tf_hint"), srcs, errs))

    def _step_ruling(self, d: Path):
        st = stt.read(d) or {}
        f = st.get("pending_ruling")
        if not f or not (d / stt.SOURCE_DIR / f).is_file():
            rec, _ = self._new_step(d, "ruling")
            self._finish_step(d, rec, state="error", note="找不到裁定文件", last_step="ruling")
            return None
        return self._role1(d, "ruling", lambda srcs: prompts.task_ruling(d.name, f, st.get("pending_extra")))

    # 角色二：寫實現
    def _step_impl(self, d: Path):
        code = d.name
        st = stt.read(d) or {}
        rec, log_dir = self._new_step(d, "impl")
        base, ws = self._prepare(d, "impl", log_dir)
        try:
            wd = ws / "strategies" / code
            shutil.copyfile(d / "規則單.md", wd / "規則單.md")
            if (d / "strategy.py").is_file():
                shutil.copyfile(d / "strategy.py", wd / "strategy.py")
            self._ws_common_docs(ws)
            for rel in ("src/fx/backtest/strategy.py", "src/fx/indicators.py", "src/fx/strategies/ma_cross.py"):
                (ws / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / rel, ws / rel)
            demo = ws / "strategies" / "ma_cross_demo"
            demo.mkdir(parents=True)
            for n in ("規則單.md", "strategy.py"):
                if (DEMO_DIR / n).is_file():
                    shutil.copyfile(DEMO_DIR / n, demo / n)
            s0, e0 = self.cfg.verify_start, self.cfg.verify_end
            task = prompts.task_impl(code, s0, e0, st.get("rerun_note"))
            allow = [f"Edit(strategies/{code}/strategy.py)",
                     f"Bash(python -m fx strategy lint {code})", f"Bash(python -m fx strategy lint {code} --json)",
                     f"Bash(python -m fx strategy verify {code} --start {s0} --end {e0})",
                     f"Bash(python -m fx strategy verify {code})"]
            prof = sandbox.tool_profile(ws, with_data=True, data_dir=getattr(self.tools, "data_dir", None)) \
                if self.cfg.os_sandbox else None
            res = self._call(d, "impl", "impl", task, base, ws, log_dir, allow, prof)
            self._usage(rec, res)
            if res.outcome != "ok":
                return self._fail_claude(d, rec, res, "impl")
            block = prompts.parse_result_block(res.result_text) or {}
            if block.get("status") == "blocked":
                issues = [str(x)[:2000] for x in (block.get("issues") or []) if str(x).strip()][:30] or \
                    ["寫實現的代理說規則單有歧義，但沒有列出具體問題"]
                self._finish_step(d, rec, state="impl_blocked", note=f"規則單有 {len(issues)} 處需要澄清",
                                  blocked_issues=issues, last_step="impl", rerun_note=None)
                return None
            if not _safe_copy_text(wd / "strategy.py", d / "strategy.py"):
                self._finish_step(d, rec, state="impl_failed", note="沒有產出 strategy.py", last_step="impl")
                return None
            lint = self.tools.lint(d)
            if not lint["ok"]:
                self._finish_step(d, rec, state="impl_failed", note=f"lint 有 {len(lint['errors'])} 個錯誤",
                                  lint=lint, last_step="impl",
                                  rerun_note="上次交付的 strategy.py 沒通過 lint：\n" + "\n".join(f"- {e}" for e in lint["errors"][:40]))
                return None
            ver = self.tools.verify(d, s0, e0)
            if not ver.get("passed"):
                bad = [f"{c['name']}：{c['detail']}" for c in ver.get("checks") or [] if not c.get("passed")]
                self._finish_step(d, rec, state="impl_failed", note="校驗沒有通過", lint=lint, verify=ver,
                                  last_step="impl", rerun_note="上次交付的 strategy.py 校驗沒有通過：\n"
                                  + "\n".join(f"- {x}" for x in (bad or [ver.get("text", "")]))[:6000])
                return None
            if ver.get("zero_trades"):
                self._finish_step(d, rec, state="zero_trades", note="零成交，需查原因（可以繼續，但抽查沒有成交可看）",
                                  lint=lint, verify=ver, last_step="review", rerun_note=None,
                                  blocked_issues=[])
                return None
            self._finish_step(d, rec, state="running", note=f"lint、校驗通過，{ver.get('n_trades')} 筆成交",
                              lint=lint, verify=ver, last_step="review", running_step="review", rerun_note=None,
                              blocked_issues=[])
            return "review"
        finally:
            self._cleanup(base)

    # 角色三：抽查
    def _step_review(self, d: Path):
        code = d.name
        st = stt.read(d) or {}
        ver = st.get("verify") or {}
        rec, log_dir = self._new_step(d, "review")
        if not ver.get("passed"):
            self._finish_step(d, rec, state="impl_failed", note="還沒有通過校驗，不能抽查", last_step="impl")
            return None
        if not ver.get("n_trades"):
            return self._after_review(d, rec, {"skipped": True, "overall": "零成交，沒有可抽查的成交", "verdicts": []},
                                      "零成交，沒有可抽查的成交")
        try:
            sample = self.tools.sample(d, int(self.cfg.sample_n), self.cfg.verify_start, self.cfg.verify_end)
        except Exception as e:                                      # noqa: BLE001
            self._finish_step(d, rec, state="error", note=f"抽樣失敗：{e}", last_step="review")
            return None
        base, ws = self._prepare(d, "review", log_dir)
        try:
            wd = ws / "strategies" / code
            shutil.copyfile(d / "規則單.md", wd / "規則單.md")
            (wd / "抽查").mkdir()
            shutil.copyfile(sample, wd / "抽查" / sample.name)
            (ws / "引擎統一行為.md").write_text(prompts.engine_behaviour(), encoding="utf-8")
            (ws / "calc").mkdir()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            report = f"抽查報告-{stamp}.md"
            task = prompts.task_review(code, sample.name, report)
            allow = ["Edit(calc/**)", f"Edit(strategies/{code}/抽查/{report})", "Bash(python calc/*)"]
            prof = sandbox.calc_profile(ws) if self.cfg.os_sandbox else None
            res = self._call(d, "review", "review", task, base, ws, log_dir, allow, prof, isolated=True)
            self._usage(rec, res)
            if res.outcome != "ok":
                return self._fail_claude(d, rec, res, "review")
            got = _safe_copy_text(wd / "抽查" / report, d / "抽查" / report)
            block = prompts.parse_result_block(res.result_text)
            if block is None and got:
                block = prompts.parse_result_block((d / "抽查" / report).read_text(encoding="utf-8"))
            verdicts = []
            for t in (block or {}).get("trades") or []:
                if isinstance(t, dict):
                    verdicts.append({"trade": str(t.get("trade", ""))[:40], "verdict": str(t.get("verdict", ""))[:10],
                                     "reason": str(t.get("reason", ""))[:1000]})
            info = {"report": report if got else None, "sample": sample.name, "verdicts": verdicts,
                    "overall": str((block or {}).get("overall", ""))[:2000]}
            if not verdicts or any(v["verdict"] not in ("符合", "不符合", "算不出來") for v in verdicts):
                self._finish_step(d, rec, state="review_failed", note="抽查沒有給出可讀的結論",
                                  review=info, last_step="review")
                return None
            bad = [v for v in verdicts if v["verdict"] == "不符合"]
            if bad:
                self._finish_step(d, rec, state="review_mismatch", note=f"{len(bad)} 筆不符合規則單",
                                  review=info, last_step="review",
                                  rerun_note="抽查發現不符合規則單的成交：\n" + "\n".join(f"- 第 {v['trade']} 筆：{v['reason']}" for v in bad))
                return None
            unk = sum(1 for v in verdicts if v["verdict"] == "算不出來")
            return self._after_review(d, rec, info, f"{len(verdicts)} 筆抽查沒有不符合" + (f"（{unk} 筆算不出來）" if unk else ""))
        finally:
            self._cleanup(base)

    def _after_review(self, d: Path, rec: dict, info: dict, note: str):
        st = stt.read(d) or {}
        if st.get("auto_freeze"):
            self._finish_step(d, rec, state="running", note=note, review=info, last_step="freeze",
                              running_step="freeze")
            return "freeze"
        self._finish_step(d, rec, state="freezable", note=note, review=info, last_step="freeze")
        return None

    def _step_freeze(self, d: Path):
        rec, _ = self._new_step(d, "freeze")
        try:
            r = self.tools.freeze(d)
        except Exception as e:                                      # noqa: BLE001
            self._finish_step(d, rec, state="freezable", note=str(e), last_step="freeze")
            return None
        self._finish_step(d, rec, state="frozen", note=f"已凍結 v{r.get('version')}", last_step=None)
        return None


def _tail(p: Path, n: int) -> str:
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 64_000))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(data.splitlines()[-n:])
