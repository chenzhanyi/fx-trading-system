"""策略生成的狀態機與任務隊列。

一個導入的思路 = 一條任務（以策略代號標識）。同時最多 max_parallel 條任務在跑，其餘排隊；同一策略同一時間只有一步在跑。
一條任務被取出後連續做下去（寫規則單 → 寫實現 → 抽查 → 〔自動凍結〕），直到停在需要用戶處理的狀態。
生成服務重啟時恢復尚未開始的步驟。已開始且缺少結束記錄的步驟保留現場，等用戶核對。
"""
from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..data.config import ROOT
from . import claude as cl
from . import codex as cx
from . import agents, data_gap, prompts, questions as qs, sandbox, state as stt, review_calc
from .tools import ProcTools, git_commit
from .flow_support import COPY_MAX, FlowError
from .flow_read import FlowReadMixin as _FlowReadMixin
from .flow_queue import FlowQueueMixin as _FlowQueueMixin

# 新規則單取代舊實現時的封存位置：strategies/<代號>/.versions/superseded/<那一步的日誌目錄名>/
#（.versions/v<N>/ 是凍結版本的封存，見 repair_archive.py；兩者並列、互不覆蓋）
SUPERSEDED_DIR = "superseded"
SUPERSEDED_NOTE = "封存說明.json"
REVIEW_DIR = "抽查"
DEMO_DIR = ROOT / "strategies" / "ma_cross_demo"
COT_API_DOC = prompts.COT_API_DOC
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,63}")
EFFORTS = ("low", "medium", "high")
PROVIDERS = {"claude": "Claude Code CLI", "codex": "Codex CLI"}
# 自動重試一次（把失敗原因附進下一次的任務說明，沿用 lint_errors / rerun_note 機制）只對這些狀態；
# 抽查不符、等裁定、實現受阻等要人看的狀態不自動重試。
AUTO_RETRY_STATES = {"sheet_failed", "impl_failed", "review_failed"}
# ── AI 補完模式（ruling_mode=="ai"）的自動推進：大浪淘沙，流程不停下等用戶（用戶 2026-12-08 裁定）──
# 三份預算都只在自動流程裡往上加，只有用戶手動「重新…」才歸零（見 flow_queue.rerun），因此任何路徑都有限步內停在
# frozen / freezable / skipped / eliminated 之一。
RULE_FILL_MAX_ROUNDS = 3        # AI 補規則總預算：寫實現受阻、抽查規則含糊、抽查不符的後備、遺留的未決問題共用
MISMATCH_REIMPL_MAX = 2         # 抽查不符：帶不符理由自動重寫實現的輪數
FAIL_RETRY_MAX = 2              # 出錯／沒結論：自動重試同一步的次數（沿用 auto_retries 計數，不另計）
AI_FILL_STATES = {"impl_blocked": "寫實現受阻", "review_unclear": "抽查發現規則含糊", "awaiting_ruling": "規則單仍有未決問題"}
AI_FAIL_STATES = {"review_failed", "sheet_failed", "impl_failed", "zero_trades", "error", "tunable_failed"}
INTERRUPT_RESUME_MAX = 3                # 同一步連續中斷幾次後停下等人核實
AI_AUTO_STATES = set(AI_FILL_STATES) | AI_FAIL_STATES | {"review_mismatch", "engine_gap", "interrupted"}
AI_BUDGET_RESET = {"rule_fill_rounds": 0, "mismatch_rounds": 0, "auto_retries": 0, "ai_fill_rounds": 0,
                   "auto_next_at": None, "eliminated": None}
SUPPLEMENT_STATES = ("impl_blocked", "review_mismatch", "review_unclear", "engine_gap", "impl_failed", "zero_trades")


def _manual_cot_gate(*views):
    """Fail closed if either original manual text or its scrubbed view needs COT."""
    from ..inbox.dependencies import classify_manual

    results = [classify_manual(str(view or "")) for view in views]
    return next((result for result in results if result.get("blocked") is True), results[-1] if results else {})


def check_models(models) -> dict:
    """各環節的模型與力度：{"sheet": {"model": "sonnet", "effort": "low"}, …}；缺的環節沿用全局設置。"""
    if models in (None, {}):
        return {}
    if not isinstance(models, dict):
        raise stt.ImportError_("模型設置格式不對")
    out = {}
    for role, v in models.items():
        if role not in stt.ROLES or not isinstance(v, dict):
            raise stt.ImportError_(f"模型設置裡有不認識的環節：{role}")
        m, e = v.get("model"), v.get("effort")
        rec = {}
        if m not in (None, ""):
            if not isinstance(m, str) or not MODEL_RE.fullmatch(m):
                raise stt.ImportError_(f"{role} 的模型名不對")
            rec["model"] = m
        if e not in (None, ""):
            if e not in EFFORTS:
                raise stt.ImportError_(f"{role} 的力度只能是 low、medium、high")
            rec["effort"] = e
        if rec:
            out[role] = rec
    return out


def _json_canon(value):
    """以 JSON 正規形式比較（狀態檔讀回後 tuple 變 list，鍵序不同）；內容任何差異仍判不同。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@dataclass
class GenConfig:
    provider: str = "claude"
    claude_bin: str = "claude"
    codex_bin: str = "codex"
    codex_model: str | None = None
    codex_effort: str = "medium"
    agent_profiles: dict = field(default_factory=dict)
    model: str = "opus"
    effort: str = "medium"
    max_parallel: int = 2
    timeout_minutes: float = 45
    verify_timeout_minutes: float = 60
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
    ai_autopilot: bool = True                  # AI 補完模式的任務停下時自動推進（補規則／重寫／重試／淘汰）
    ai_retry_backoff_s: list = field(default_factory=lambda: [120, 900])   # 第 1、2 次出錯重試前的等待
    ai_scan_interval_s: float = 60             # 掃描停住的 AI 任務的間隔（啟動時先掃一次）
    ai_tunable_migration: bool = True          # 2026-12-08 裁定：參數全固定的已凍結 AI 任務自動排入「轉調參」

    def __post_init__(self):
        v = self.verify_timeout_minutes
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 1 <= v <= 120:
            raise ValueError("gen.verify_timeout_minutes 應為 1–120 之間的分鐘數")

    @classmethod
    def from_settings(cls, st: dict | None) -> "GenConfig":
        st = dict(st or {})
        known = {k: st[k] for k in cls.__dataclass_fields__ if k in st and st[k] is not None}
        return cls(**known)


def _resolve_cli(bin_: str) -> str | None:
    p = Path(bin_).expanduser()
    if p.is_absolute():
        return shutil.which(str(p))
    found = shutil.which(bin_)
    if found:
        return found
    for directory in (Path.home() / ".npm-global/bin", Path.home() / ".local/bin", Path("/opt/homebrew/bin"),
                      Path("/usr/local/bin")):
        found = shutil.which(str(directory / bin_))
        if found:
            return found
    return None


def resolve_claude(bin_: str) -> str | None:
    return _resolve_cli(bin_) or shutil.which(str(Path.home() / ".claude/local" / bin_))


def resolve_codex(bin_: str) -> str | None:
    path = _resolve_cli(bin_)
    if not path and bin_ == "codex":
        path = shutil.which("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
    return path


def _safe_copy_text(src: Path, dst: Path, *, generated_impl=False) -> bool:
    """只拷普通文件（不跟符號鏈接）、大小有上限、必須是 UTF-8 文本。"""
    if src.is_symlink() or not src.is_file() or src.stat().st_size > COPY_MAX:
        return False
    data = src.read_bytes()
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if generated_impl:
        # An implementation retry starts with a copy of the existing file. If the model
        # returns it untouched, retain the original provenance, including an unstamped legacy file.
        if (not dst.is_symlink() and dst.is_file() and dst.stat().st_size == len(data)
                and dst.read_bytes() == data):
            return True
        from ..stratgen.engine_stamp import stamp_generated_source
        from ..stratgen.freeze import deps_sha256
        data = stamp_generated_source(data, deps_sha256()["combined"])
    if len(data) > COPY_MAX:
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


class _ProviderFailed(Exception):
    """轉調參途中 AI 調用失敗（額度、逾時等）：交回 _fail_provider 照常暫停或重試。"""

    def __init__(self, res):
        super().__init__(res.message or res.outcome)
        self.res = res


class Flow(_FlowReadMixin, _FlowQueueMixin):
    @property
    def _stopping(self):
        # The service signal must reach provider cancellation even while intake is winding down.
        return self._stop_event.is_set()

    @_stopping.setter
    def _stopping(self, value):
        if value:
            self._stop_event.set()
        else:
            self._stop_event.clear()

    def __init__(self, strategies_dir: Path, *, cfg: GenConfig | None = None, tools=None, symbols: dict | None = None,
                 log_root: Path | None = None, ws_root: Path | None = None, reserved: set = frozenset(),
                 data_dir: Path | None = None, start_workers: bool = True, git: bool | None = None,
                 stop_event: threading.Event | None = None):
        from ..data import config
        self.root = Path(strategies_dir).resolve()
        self.data_dir = Path(data_dir or (self.root.parent / "data")).resolve()
        self.inbox_source_resolver = None
        self.cfg = cfg or GenConfig.from_settings(config.settings().get("gen"))
        self.symbols = symbols if symbols is not None else config.symbols()
        self.tools = tools or ProcTools(data_dir=data_dir, timeout_s=1800,
                                       verify_timeout_s=float(self.cfg.verify_timeout_minutes) * 60,
                                       output_limit_bytes=int(float(self.cfg.max_output_mb) * 1024 * 1024))
        lr = Path(log_root) if log_root else Path(self.cfg.log_dir)
        self.log_root = (lr if lr.is_absolute() else ROOT / lr).resolve()
        self.provider_file = self.log_root / "_provider.json"
        self.provider = self._read_provider()
        self.agent_profiles = agents.load_profiles(self.cfg.agent_profiles)
        self.agent_roles_file = self.log_root / "_agent_roles.json"
        self.agent_roles = self._read_agent_roles()
        self.ws_root = Path(ws_root or Path(tempfile.gettempdir()) / "fx-stratgen").resolve()
        self.reserved = set(reserved)
        self.git = self.cfg.git_commit if git is None else git
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._queue: collections.deque = collections.deque()       # (code, step)
        self._active: set[str] = set()                              # 排隊中或運行中的代號
        self._running: dict[str, dict] = {}                          # 代號 → {"step", "proc", "cancel"}
        self.paused = False
        self.pause_reason = ""
        self.pause_since: str | None = None
        self.pause_provider: str | None = None
        self.pause_agent: str | None = None
        self.pause_count = 0                                        # 累計暫停次數（轉換計劃靠它認出「又暫停了一次」）
        self.pause_file = self.root / ".genflow-service" / "queue.json"
        self._auto_resume_at = None
        self._plan_controls_quota = False
        self._stop_event = stop_event or threading.Event()
        self._threads = []
        if isinstance(self.tools, ProcTools):
            self.tools.set_flow_hooks(progress_path=self._proc_progress_path, on_start=self._proc_started,
                                      on_finish=self._proc_finished, cancelled=self._proc_cancelled,
                                      on_progress=self._proc_progress)
        self._restore_queue_pause()
        self.recover()
        if start_workers:
            self.start_workers()

    def start_workers(self):
        """獨立服務先恢復計畫額度、設好准入和收件來源，再開放派工。"""
        with self._cv:
            if self._stopping:
                raise RuntimeError("生成服務正在停止")
            if self._threads:
                return
            for i in range(max(1, int(self.cfg.max_parallel))):
                t = threading.Thread(target=self._worker, daemon=True, name=f"genflow-{i}")
                t.start()
                self._threads.append(t)
            if self.cfg.ai_autopilot:
                t = threading.Thread(target=self._ai_scanner, daemon=True, name="genflow-ai-scan")
                t.start()
                self._threads.append(t)

    def _read_provider(self) -> str:
        try:
            provider = json.loads(self.provider_file.read_text(encoding="utf-8")).get("provider")
        except (OSError, ValueError, AttributeError):
            provider = None
        if isinstance(provider, str) and provider in PROVIDERS:
            return provider
        if self.cfg.provider not in PROVIDERS:
            raise ValueError("gen.provider 應為 claude 或 codex")
        return self.cfg.provider

    def select_provider(self, provider) -> dict:
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise FlowError(400, "請選擇 Claude Code CLI 或 Codex CLI")
        with self._cv:
            if provider == self.provider:
                return {"ok": True, "provider": provider}
            self.provider_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.provider_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"provider": provider}) + "\n", encoding="utf-8")
            os.replace(tmp, self.provider_file)
            self.provider = provider
            if not self.pause_agent:
                self._clear_pause()
            self._cv.notify_all()
        return {"ok": True, "provider": provider}

    def _read_agent_roles(self) -> dict:
        try:
            roles = json.loads(self.agent_roles_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            roles = {}
        if not isinstance(roles, dict):
            roles = {}
        # 階段綁定獨立保存，升級後舊的 Sol 代號不能再派工。保留其他明確選擇。
        if "codex-sol" not in self.agent_profiles and "codex-astra" in self.agent_profiles:
            roles = {role: "codex-astra" if choice == "codex-sol" else choice for role, choice in roles.items()}
        return {role: roles.get(role) if isinstance(roles.get(role), str) else None for role in stt.ROLES}

    def select_agents(self, roles) -> dict:
        if not isinstance(roles, dict) or roles.keys() != set(stt.ROLES):
            raise FlowError(400, "請提供寫規則單、寫實現與抽查三個階段的 Agent 選擇")
        with self._cv:
            for role, agent in roles.items():
                if agent is None or agent == self.agent_roles[role]:
                    continue
                if not isinstance(agent, str) or agent not in self.agent_profiles:
                    raise FlowError(400, f"{role} 選擇的 Agent 不存在")
                profile = self.agent_profiles[agent]
                if not self._resolve_provider(profile["provider"], profile["binary"]):
                    raise FlowError(400, f"{agent} 的 CLI 不可用")
            self.agent_roles_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.agent_roles_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(roles) + "\n", encoding="utf-8")
            os.replace(tmp, self.agent_roles_file)
            self.agent_roles = dict(roles)
            if self.pause_agent and self.pause_agent not in roles.values():
                self._clear_pause()
                self._cv.notify_all()
        return {"ok": True, "agent_roles": roles}

    @staticmethod
    def _resolve_provider(provider: str, configured: str) -> str | None:
        resolve = resolve_codex if provider == "codex" else resolve_claude
        return resolve(configured)

    # ── 恢復 ─────────────────────────────────────────────
    def recover(self):
        queued = []
        for d in stt.list_dirs(self.root):
            st = stt.read(d) or {}
            state = st.get("state")
            if state == "freezable":
                # 舊版把「原版已凍結」也當成凍結失敗。只校正流程，不重寫凍結或篩選記錄。
                if current := self._confirmed_freeze(d, st):
                    stt.update(d, **self._retained_version(st, current))
            elif state in stt.ACTIVE:
                step = st.get("queued_step" if state == "queued" else "running_step") or st.get("last_step")
                # 新寫入的入隊記錄可直接還原；步驟一旦開始會先清掉 queued_at。
                # 人工複審倉位沿用原契約，每次服務重啟後都要再確認校驗區間。
                if (state == "queued" and step in stt.STEPS and isinstance(st.get("queued_at"), str)
                        and not st.get("manual_verify_range")):
                    queued.append((st["queued_at"], d.name, step))
                elif state == "running" and step in stt.STEPS and st.get("handoff_step") == step:
                    # 上一步與後繼步驟同時落盤；後繼步驟還沒被取走，故不重跑已完成的一步。
                    with self._cv:
                        self._enqueue_locked(d, step, {**st, "state": "interrupted"},
                                             plan_id=st.get("retry_plan_id"))
                elif state == "running":
                    self._hold_interrupted(d, st, step)
                else:
                    stt.update(d, state="interrupted", last_step=step, running_step=None, queued_step=None,
                               state_note=f"服務重啟時仍在排隊，已中斷，可從「{stt.STEPS.get(step, step)}」繼續")
            elif state == "interrupted" and not st.get("recovery_hold") and str(st.get("state_note")).startswith(
                    ("平台重啟時這一步還在運行中", "平台關閉，這一步可以繼續", "平台關閉，子程序已停止並回收")):
                # 舊控制台可能已在切換前停下程序或寫過一次「中斷」，當時並未區分是否能重送。
                self._hold_interrupted(d, st, st.get("last_step"))
            elif state == "zero_trades":
                if self._verification_sizing_issue(d, st):
                    continue  # 舊倉位需用戶逐條決定，啟動服務不改狀態、不排隊。
                if self._verified_zero_trades(st):
                    info = {"skipped": True, "overall": "校驗區間零成交，已跳過成交抽查", "verdicts": []}
                    if st.get("auto_freeze"):
                        self._enqueue(d, "review")
                    else:
                        if "verification_sizing" in st["verify"]:
                            info["verification_sizing"] = st["verify"]["verification_sizing"]
                        stt.update(d, state="freezable", review=info, last_step="freeze",
                                   state_note="校驗區間零成交，待優化；可由用戶決定是否凍結")
                else:
                    stt.update(d, state="impl_failed", last_step="impl",
                               state_note="舊零成交記錄缺少通過校驗且成交數為零的證據，請重跑實現校驗")
        with self._cv:
            for _, code, step in sorted(queued):
                self._queue.append((code, step))
                self._active.add(code)

    def _interruption_hold(self, st, step, steps) -> bool:
        """中斷的步驟要不要停下等人核實。AI 補完任務照用戶 12-08 裁定自動從同一步續跑：取得流程鎖即證明舊的本機
        程序已退出，最多多一次外部呼叫；同一步連續中斷 INTERRUPT_RESUME_MAX 次（多半是它拖垮服務）才停下。"""
        if not self.ai_autopilot_on(st):
            return True
        streak = 0
        for row in reversed(steps):
            if not isinstance(row, dict) or row.get("step") != step or row.get("outcome") != "interrupted":
                break
            streak += 1
        return streak >= INTERRUPT_RESUME_MAX

    def _hold_interrupted(self, d, st, step, reason="服務重啟"):
        changes = {}
        steps = list(st.get("steps") or [])
        attempt = st.get("active_attempt")
        if isinstance(attempt, dict) and attempt.get("step") == step:
            steps.append({**attempt, "outcome": "interrupted"})
        hold = self._interruption_hold(st, step, steps)
        note = f"{reason}時「{stt.STEPS.get(step, step)}」已中斷" + (
            "，結果待核實。請核對步驟日誌、生成工具的執行紀錄與已有產物，再決定是否重跑。" if hold
            else "，會自動從這一步重新執行。")
        if len(steps) > len(st.get("steps") or []):
            steps[-1]["message"] = note
            changes["steps"] = steps
        stt.update(d, state="interrupted", state_note=note, last_step=step, running_step=None,
                   queued_step=None, handoff_step=None, active_attempt=None, recovery_hold=hold, **changes)

    # ── 路徑 ─────────────────────────────────────────────
    def code_dir(self, code: str) -> Path:
        if not isinstance(code, str) or not stt.CODE_RE.fullmatch(code):
            raise FlowError(400, "策略代號格式不對")
        d = (self.root / code).resolve()
        state_file = d / stt.STATE_NAME
        if d.parent != self.root or state_file.is_symlink() or not state_file.is_file():
            raise FlowError(404, "找不到這條生成任務")
        return d

    # ── 導入 ─────────────────────────────────────────────
    def import_items(self, items, auto_freeze: bool = False, ruling_mode: str = "manual") -> dict:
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
                from ..inbox.claims import scrub
                safe_fname = scrub(fname).strip()
                if "〔成績宣稱已裁掉〕" in safe_fname or not re.sub(r"[^A-Za-z0-9]", "", safe_fname):
                    safe_fname = ""
                code = it.get("code") or ""
                if not isinstance(code, str):
                    raise stt.ImportError_("代號格式不對")
                code = code.strip() or stt.code_from_filename(safe_fname, taken)
                source_ref = it.get("source_ref")
                source_capture = None
                supplied_origin = it.get("origin")
                if supplied_origin is not None and (not isinstance(supplied_origin, dict)
                        or len(json.dumps(supplied_origin, ensure_ascii=False)) > 4000):
                    raise stt.ImportError_("來源信息格式不對")
                if source_ref is not None:
                    if "text" in it:
                        raise stt.ImportError_("收件庫 key 導入不能同時帶 caller text")
                    if not callable(self.inbox_source_resolver):
                        raise stt.ImportError_("收件庫來源解析器未啟用")
                    try:
                        prepared = self.inbox_source_resolver(source_ref)
                    except Exception as e:
                        message = getattr(e, "message", None) or str(e)
                        raise stt.ImportError_(message) from None
                    text = prepared.get("text")
                    if not isinstance(text, str):
                        raise stt.ImportError_("收件庫來源沒有可導入的單想法文本")
                    text = stt.check_text(text, max_bytes)
                    sym = prepared.get("symbol")
                    if it.get("symbol") not in (None, "", sym):
                        raise stt.ImportError_("caller 品種與收件庫來源不一致")
                    if it.get("tf_hint") not in (None, "", prepared.get("tf_hint")):
                        raise stt.ImportError_("caller 週期與收件庫來源不一致")
                    receipt = prepared.get("archive")
                    source_capture = {"kind": "inbox", "key": source_ref.get("key"),
                                      "fingerprint": prepared.get("fingerprint"),
                                      "normalized_sha256": prepared.get("normalized_sha256"),
                                      "version": prepared.get("version"),
                                      "raw_sha256": prepared.get("raw_sha256"), "archive": receipt,
                                      "cot_binding": prepared.get("cot_binding"),
                                      "prepared_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                                      "prepared_size_bytes": len(text.encode("utf-8"))}
                    origin = dict(supplied_origin or {})
                    origin.pop("cot_binding", None)
                    # Index-owned identity/path replace values supplied by a caller;
                    # explicit lineage fields such as family_id remain intact.
                    origin.update({"kind": "收件庫", "key": source_ref.get("key"),
                                   "fingerprint": prepared.get("fingerprint"),
                                   "path": prepared.get("path")})
                    if prepared.get("cot_binding") is not None:
                        origin["cot_binding"] = prepared["cot_binding"]
                    if receipt:
                        origin["source_archive"] = receipt
                    source_filename = safe_fname or f"{code}.md"
                    tf = prepared.get("tf_hint") or None
                else:
                    if isinstance(supplied_origin, dict) and (supplied_origin.get("key") or supplied_origin.get("kind") == "收件庫"):
                        raise stt.ImportError_("收件庫來源必須使用 key/fingerprint 解析，不能用 origin/text 代替原件")
                    raw_text = it.get("text")
                    if not isinstance(raw_text, str):
                        raise stt.ImportError_("內容不是文本")
                    raw_bytes = raw_text.encode("utf-8")
                    # Validate the received string before normalization, but archive
                    # its exact UTF-8 representation (including original CRLF).
                    stt.check_text(raw_text, max_bytes)
                    from ..inbox.claims import scrub
                    from ..inbox.dependencies import COT_LABEL
                    from ..inbox.ingest import SourceArchive
                    archive = SourceArchive(self.data_dir / "source_archive")
                    try:
                        receipt = archive.put(raw_bytes, filename=fname or "manual.txt")
                    except OSError as e:
                        raise stt.ImportError_(f"原文封存失敗：{e}") from None
                    text = stt.check_text(scrub(raw_text), max_bytes)
                    cot = _manual_cot_gate(raw_text, text)
                    if cot.get("blocked") is True:
                        raise stt.ImportError_(f"{cot.get('label') or COT_LABEL}：{cot.get('reason') or '來源條件依賴未接入外部數據'}")
                    source_capture = {"kind": "manual", "raw_sha256": receipt["sha256"],
                                      "received_utf8_sha256": receipt["sha256"], "archive": receipt,
                                      "prepared_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                                      "prepared_size_bytes": len(text.encode("utf-8")), "cot": cot}
                    origin = dict(supplied_origin or {})
                    origin.pop("path", None)
                    origin["source_archive"] = receipt
                    sym = it.get("symbol") or "EURUSD"
                    tf = it.get("tf_hint") or None
                    source_filename = safe_fname
                if not sym:
                    sym = it.get("symbol") or "EURUSD"
                if sym not in self.symbols:
                    raise stt.ImportError_(f"品種 {sym} 不在配置裡")
                if tf is not None and tf not in ("M1", "M5", "M15", "H1", "H4", "D1"):
                    raise stt.ImportError_("判定週期提示只能是 M1、M5、M15、H1、H4、D1 或留空")
                mode = it.get("ruling_mode") or ruling_mode or "manual"
                if mode not in stt.RULING_MODES:
                    raise stt.ImportError_("未決問題處理方式只能是「等我裁定」或「AI 補完」")
                models = check_models(it.get("models"))
                self.root.mkdir(parents=True, exist_ok=True)
                d = stt.create(self.root, code=code, text=text, symbol=sym, tf_hint=tf,
                               auto_freeze=bool(it.get("auto_freeze", auto_freeze)), filename=source_filename or None,
                               reserved=self.reserved, ruling_mode=mode, models=models,
                               auto_retry=bool(it.get("auto_retry", False)), origin=origin,
                               source_capture=source_capture)
                taken.add(code)
                commit = self._commit(d, "導入思路說明")
                out.append({"ok": True, "filename": fname, "code": code, "commit": commit})
            except (stt.ImportError_, ValueError) as e:
                out.append({"ok": False, "filename": fname, "error": str(e)})
        return {"results": out}

    # ── 操作 ─────────────────────────────────────────────
    def _resource_cot_task(self, d: Path, st: dict) -> None:
        """「可重新生成（COT 已接入）」：從收件庫重新取得來源（2026-11-22）。

        早期導入的任務沒有原件封存與 COT 授權綁定，重跑時仍被舊攔截擋下。這裡走與新導入相同的
        解析器：核對想法指紋未變、COT 資格已核實、原件封存，取得授權綁定後寫回來源與 source_capture，
        之後才從寫規則單重來。指紋變了、沒有綁定或解析失敗都拒絕，不放寬任何檢查。
        """
        origin = st.get("origin") if isinstance(st.get("origin"), dict) else {}
        key, fingerprint = origin.get("key"), origin.get("fingerprint")
        if origin.get("kind") != "收件庫" or not key or not fingerprint:
            raise FlowError(409, "這條任務不是從收件庫導入，無法自動重新取得來源")
        if not callable(self.inbox_source_resolver):
            raise FlowError(409, "收件庫來源解析器未啟用")
        try:
            prepared = self.inbox_source_resolver({"key": key, "fingerprint": fingerprint})
        except Exception as e:
            raise FlowError(409, f"重新取得收件庫來源失敗：{getattr(e, 'message', None) or e}") from None
        text = prepared.get("text")
        if not isinstance(text, str) or prepared.get("cot_binding") is None:
            raise FlowError(409, "收件庫來源沒有 COT 授權綁定，仍不可生成")
        text = stt.check_text(text, int(self.cfg.upload_max_kb) * 1024)
        receipt = prepared.get("archive")
        capture = {"kind": "inbox", "key": key, "fingerprint": prepared.get("fingerprint"),
                   "normalized_sha256": prepared.get("normalized_sha256"), "version": prepared.get("version"),
                   "raw_sha256": prepared.get("raw_sha256"), "archive": receipt,
                   "cot_binding": prepared.get("cot_binding"),
                   "prepared_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                   "prepared_size_bytes": len(text.encode("utf-8"))}
        new_origin = {**origin, "fingerprint": prepared.get("fingerprint"), "path": prepared.get("path"),
                      "cot_binding": prepared["cot_binding"]}
        if receipt:
            new_origin["source_archive"] = receipt
        primary = d / stt.SOURCE_DIR / stt.ORIGINAL_NAME
        primary.parent.mkdir(exist_ok=True)
        tmp = primary.with_suffix(".tmp")
        tmp.write_bytes(text.encode("utf-8"))
        os.replace(tmp, primary)
        stt.update(d, source_capture=capture, origin=new_origin,
                   state_note="已從收件庫重新取得來源（含 COT 授權綁定）")
        self._commit(d, "COT 已接入：從收件庫重新取得來源")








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
            if s not in SUPPLEMENT_STATES:
                raise FlowError(400, "現在不需要補充裁定")
            if not isinstance(supplement, str) or not supplement.strip() or len(supplement) > qs.MAX_TEXT:
                raise FlowError(400, f"補充說明不能是空的，也不能超過 {qs.MAX_TEXT} 字")
            issues = st.get("blocked_issues") if s in ("impl_blocked", "review_unclear") else None
            heading = "抽查發現的含糊條款（供參考）" if s == "review_unclear" else None
            text = qs.ruling_markdown([], {}, extra_issues=issues, issues_heading=heading)
            text += "\n## 用戶補充說明\n\n" + "\n".join("> " + x for x in supplement.split("\n")) + "\n"
            f = qs.write_ruling(d, text)
            stt.update(d, pending_ruling=f.name, pending_extra="\n".join(f"- {x}" for x in (issues or [])) or None)
            self._commit(d, "保存用戶補充裁定")
            self._enqueue(d, "ruling")
            return {"ok": True, "file": f.name}
        if not self.actions(st)["rule"]:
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
        with self._cv:
            st = stt.read(d) or {}
            if st.get("state") in ("freezable", "frozen") and (current := self._confirmed_freeze(d, st)):
                if st["state"] == "freezable":
                    stt.update(d, **self._retained_version(st, current))
                return {"ok": True, "already_frozen": True, "version": current["version"]}
            if st.get("state") != "freezable":
                raise FlowError(400, "現在不能凍結")
            issue = self._freeze_issue(d, st)
            if issue:
                raise FlowError(400, issue)
            self._enqueue(d, "freeze")
            return {"ok": True}

    def _freeze_issue(self, d: Path, st: dict) -> str | None:
        issue = self._verification_sizing_issue(d, st) or stt.review_freeze_issue(st)
        check = getattr(self.tools, "freeze_issue", None)
        return issue or (check(d) if check else None)

    # ── 隊列 ─────────────────────────────────────────────





    # ── 每一步 ───────────────────────────────────────────
    def _new_step(self, d: Path, step: str, *, uses_agent: bool = True) -> tuple[dict, Path]:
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
                run = self._running[d.name]
                info = {}
                if step != "freeze" and uses_agent:
                    role = "sheet" if step in ("ruling", "tunable") else step
                    provider, _, model, effort, agent = self._execution(d, role, run)
                    info = {"provider": provider, "model": model, "effort": effort, "agent": agent}
                    rec.update(info)
                run["execution_info"] = info
                run["log_dir"] = str(log_dir)
                run["log_dirs"] = [str(log_dir)]
                stt.update(d, active_attempt=rec)
        return rec, log_dir

    def _finish_step(self, d: Path, rec: dict, *, state: str, note: str, **extra) -> None:
        if (state in ("impl_failed", "review_failed", "error") or rec.get("failure_kind") == "manual_reverify") and rec.get("step") in ("impl", "verify", "review"):
            with self._lock:
                run = self._running.get(d.name)
                cancelled = bool(run and run.get("cancel"))
                stopping = self._stopping
            if cancelled:
                state, note = "cancelled", "已取消，子程序已停止並回收；可從這一步重跑" + ("\n" + note if note else "")
            elif stopping:
                state, note = "interrupted", "平台關閉，子程序已停止並回收；可從這一步繼續" + ("\n" + note if note else "")
        if state == "interrupted":
            # 叫停本機程序不能證明外部工作未受理；校驗之前也可能已寫入實現。
            current = stt.read(d) or {}
            hold = self._interruption_hold(current, rec["step"], [*(current.get("steps") or []),
                                                                  {"step": rec["step"], "outcome": "interrupted"}])
            note = f"「{stt.STEPS[rec['step']]}」已中斷，" + (
                "請核對步驟日誌與已有產物後再決定是否重跑。" if hold else "會自動從這一步重新執行。")
            extra["recovery_hold"] = hold
            rec["outcome"] = "interrupted"
        rec["finished"] = stt.now_iso()
        t0 = datetime.fromisoformat(rec["started"])
        rec["seconds"] = round((datetime.fromisoformat(rec["finished"]) - t0).total_seconds(), 1)
        rec["message"] = note
        if rec.get("step") in ("sheet", "ruling", "impl", "verify", "review"):
            artifacts = {}
            for key, name in (("sheet_sha256", "規則單.md"), ("code_sha256", "strategy.py")):
                path = d / name
                try:
                    artifacts[key] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                except OSError:
                    artifacts[key] = None
            try:
                from ..stratgen.sheet import parse
                parsed = parse(d / "規則單.md")
                params = [{"name": p.name, "default": p.default_raw.strip(),
                           "range": p.range_raw.strip(), "meaning": p.meaning.strip()}
                          for p in parsed.params]
                artifacts["params_sha256"] = hashlib.sha256(json.dumps(
                    params, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            except (OSError, ValueError):
                artifacts["params_sha256"] = None
            for key, name in (("verify_record_sha256", "校驗記錄.json"),):
                path = d / name
                try:
                    artifacts[key] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                except OSError:
                    artifacts[key] = None
            record = extra.get("verify", extra.get("review"))
            if record is not None:
                artifacts["result_sha256"] = hashlib.sha256(json.dumps(
                    record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()
            rec["artifact_fingerprints"] = artifacts
        with self._cv, stt.lock_for(d):
            st = stt.read(d) or {}
            st["steps"] = (st.get("steps") or []) + [rec]
            st.update({"state": state, "state_note": note, "running_step": None, "active_attempt": None,
                       "handoff_step": extra.get("running_step") if state == "running" else None, **extra})
            stt.write(d, st)
        rec["commit"] = self._commit(d, f"{stt.STEPS[rec['step']]}：{stt.STATE_LABEL.get(state, state)}", rec.get("provider"))

    def _commit(self, d: Path, what: str, provider: str | None = None) -> str:
        if not self.git:
            return "未提交（設置關閉）"
        return git_commit(d, f"策略生成 {d.name}：{what}", provider=provider or self.provider)

    def _set_phase(self, d: Path, phase: str | None) -> None:
        """Expose long-running platform work from the live worker state."""
        with self._lock:
            run = self._running.get(d.name)
            if run is not None:
                run["phase"] = phase
                run["phase_started"] = stt.now_iso() if phase else None

    def _proc_progress_path(self, code: str):
        with self._lock:
            run = self._running.get(code)
            log_dir = run.get("log_dir") if run else None
        return Path(log_dir) / "progress.txt" if log_dir else None

    def _proc_started(self, code: str, proc) -> bool:
        with self._lock:
            run = self._running.get(code)
            if run is None:
                return True
            run["proc"] = proc
            return self._stopping or bool(run.get("cancel"))

    def _proc_finished(self, code: str, proc) -> None:
        with self._lock:
            run = self._running.get(code)
            if run and run.get("proc") is proc:
                run["proc"] = None

    def _proc_cancelled(self, code: str) -> bool:
        with self._lock:
            run = self._running.get(code)
            return self._stopping or bool(run and run.get("cancel"))

    def _proc_progress(self, code: str, line: str) -> None:
        match = re.search(r"PROGRESS phase=(verify|truncation) stage=([a-z0-9_]+)", line)
        if not match:
            return
        phase, stage = match.groups()
        phase_names = {
            "lint": "verify_lint", "prepare": "verify_prepare", "parameter_checks": "verify_parameters",
            "full_run_1": "verify_full_run_1", "cut_points": "verify_cut_points",
            "full_run_2": "verify_full_run_2", "truncation": "verify_truncation",
            "write_record": "verify_write_record", "baseline": "verify_truncation", "cut": "verify_truncation",
        }
        mapped = phase_names.get(stage, "verify_truncation" if phase == "truncation" else "verify")
        with self._lock:
            run = self._running.get(code)
            if run is not None and run.get("phase") != mapped:
                run["phase"] = mapped
                run["phase_started"] = stt.now_iso()

    def _fail_provider(self, d: Path, rec: dict, res: cl.RunResult, step: str):
        state = {"quota": "quota", "timeout": "error", "too_big": "error", "cancelled": "cancelled"}.get(res.outcome, "error")
        note = res.message or "AI 運行失敗"
        if state == "cancelled":
            with self._lock:
                if self._stopping and not self._running[d.name]["cancel"]:
                    state, note = "interrupted", "平台關閉，這一步可以繼續"
        if res.outcome == "quota":
            self.pause(res.message, provider=rec.get("provider"), agent=rec.get("agent"))
        self._finish_step(d, rec, state=state, note=note, last_step=step)
        return None

    def _usage(self, rec: dict, res: cl.RunResult):
        call = {"provider": rec.get("provider"), "agent": rec.get("agent"), "model": rec.get("model"),
                "outcome": res.outcome, "usage": res.usage or {}, "cost_usd": res.cost_usd,
                "num_turns": res.num_turns, "ai_seconds": res.duration_s,
                "denials": len(res.denials or [])}
        calls = rec.setdefault("calls", [])
        calls.append(call)
        if len(calls) == 1:
            # Preserve the existing single-CLI-call step record exactly.
            rec.update(outcome=res.outcome, usage=res.usage or {}, cost_usd=res.cost_usd, num_turns=res.num_turns,
                       ai_seconds=res.duration_s, denials=len(res.denials or []))
            if rec.get("provider") == "claude":
                rec["claude_seconds"] = res.duration_s
            return

        usage = {}
        for item in calls:
            for key, value in (item.get("usage") or {}).items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    usage[key] = usage.get(key, 0) + value
                elif key not in usage:
                    usage[key] = value
        costs = [item.get("cost_usd") for item in calls]
        turns = [item.get("num_turns") for item in calls]
        rec.update(outcome=res.outcome, usage=usage,
                   cost_usd=sum(costs) if all(value is not None for value in costs) else None,
                   num_turns=sum(turns) if all(value is not None for value in turns) else None,
                   ai_seconds=sum(item["ai_seconds"] for item in calls),
                   denials=sum(item["denials"] for item in calls))
        claude_calls = [item["ai_seconds"] for item in calls if item.get("provider") == "claude"]
        if claude_calls:
            rec["claude_seconds"] = sum(claude_calls)

    # 工作目錄與調用
    def _prepare(self, d: Path, step: str, log_dir: Path) -> tuple[Path, Path]:
        self.ws_root.mkdir(parents=True, exist_ok=True)
        base = Path(tempfile.mkdtemp(prefix=f"{d.name}-{step}-", dir=self.ws_root))
        ws = base / "ws"
        (ws / "strategies" / d.name).mkdir(parents=True)
        return base, ws

    def _call(self, d: Path, role: str, step: str, task: str, base: Path, ws: Path, log_dir: Path,
              allow: list[str], profile_text: str | None, isolated: bool = False,
              sheet_material: bool = False) -> cl.RunResult:
        code = d.name
        with self._lock:
            provider, configured, model, effort, agent = self._execution(d, role, self._running.get(code))
        if agent is not None and agent not in self.agent_profiles:
            return cl.RunResult(rc=None, outcome="no_start", message=f"本機 Agent {agent} 已移除，請更新階段選擇")
        binary = self._resolve_provider(provider, configured)
        if not binary:
            return cl.RunResult(rc=None, outcome="no_start", message=f"找不到 {PROVIDERS[provider]}（設置裡是 {configured}）")
        with self._lock:
            run = self._running.get(code)
            if run is not None:
                run["log_dir"] = str(log_dir)
                logs = run.setdefault("log_dirs", [])
                if str(log_dir) not in logs:
                    logs.append(str(log_dir))
        bin_dir = base / "bin"
        normalize = None
        source_reads = None
        if role == "sheet":
            src = ws / "strategies" / code / stt.SOURCE_DIR
            materials = [p for p in src.glob("*") if p.name == stt.ORIGINAL_NAME or p.name.startswith("裁定-")]
            if sheet_material:
                # 只修格式錯誤的重跑：任務就是在現有規則單上改，讀現有規則單也算讀了本步材料（6261298 之前的口徑）。
                materials.append(ws / "strategies" / code / "規則單.md")
            source_reads = data_gap.SourceReads(ws, materials)
        system_prompt = prompts.system_prompt(role)
        if provider == "codex":
            writable = [rule[5:-1].removesuffix("/**") for rule in allow if rule.startswith("Edit(")]
            argv = cx.build_argv(binary, instructions=system_prompt, task=task, writable=writable,
                                 model=model, effort=effort, role=role)
            task = argv[-1]  # Log the task actually delivered, including Codex's file tools.
            env, normalize = cx.role_env(), cx.Events(ws, [])
        else:
            bin_dir.mkdir(exist_ok=True)
            node = sandbox.find_node()
            if self.cfg.os_sandbox and profile_text is not None:
                try:
                    sandbox.write_shim(bin_dir, profile_text, isolated=isolated, node=node)
                except sandbox.SandboxUnavailable as e:
                    return cl.RunResult(rc=None, outcome="no_start", message=str(e))
                (log_dir / "sandbox.sb").write_text(profile_text, encoding="utf-8")
            elif node and not (bin_dir / "node").exists():
                os.symlink(node, bin_dir / "node")
            spec = cl.RoleSpec(role=role, allow=allow, deny=self.deny_rules(), system_prompt=system_prompt, task_prompt=task)
            settings_path = log_dir / "claude-settings.json"
            settings_path.write_text(json.dumps(cl.permission_settings(spec), ensure_ascii=False, indent=1), encoding="utf-8")
            argv = cl.build_argv(binary, spec, settings_path, model=model, effort=effort,
                                 system_prompt_mode=self.cfg.system_prompt_mode)
            env = cl.role_env(bin_dir, strategies_dir=ws / "strategies", passthrough=self.cfg.env_passthrough)
        (log_dir / "argv.json").write_text(json.dumps({"provider": provider, "agent": agent, "model": model,
                                                      "argv": argv, "cwd": str(ws), "env_keys": sorted(env)},
                                                      ensure_ascii=False, indent=1), encoding="utf-8")
        (log_dir / "task.md").write_text(task, encoding="utf-8")

        def on_start(p):
            with self._lock:
                if code in self._running:
                    self._running[code]["proc"] = p

        def cancelled():
            with self._lock:
                r = self._running.get(code)
                return self._stopping or bool(r and r["cancel"])

        def observe(event):
            if source_reads is not None:
                source_reads.observe(event)
            return normalize(event) if normalize is not None else event

        result = cl.run(argv, cwd=ws, env=env, log_dir=log_dir, timeout_s=float(self.cfg.timeout_minutes) * 60,
                        max_output_bytes=int(float(self.cfg.max_output_mb) * 1024 * 1024), on_start=on_start,
                        cancelled=cancelled, normalize=observe)
        if source_reads is not None:
            # 資料缺口的證據只認原文與裁定；現有規則單只用來判斷修錯重跑有沒有讀材料。
            result.read_sources = {n for n in source_reads.read if n != "規則單.md"}
            result.material_read = bool(source_reads.read)
        return result

    def _execution(self, d: Path, role: str, run: dict | None):
        selection = run if run is not None else {"provider": self.provider, "agent_roles": self.agent_roles}
        agent = selection["agent_roles"].get(role)
        if agent in self.agent_profiles:
            p = self.agent_profiles[agent]
            return p["provider"], p["binary"], p["model"], p["effort"], agent
        provider = selection["provider"]
        if provider == "codex":
            return provider, self.cfg.codex_bin, self.cfg.codex_model, self.cfg.codex_effort, agent
        model, effort = self.role_model(d, role)
        return provider, self.cfg.claude_bin, model, effort, agent

    def role_model(self, d: Path, role: str) -> tuple[str, str]:
        """這一步用的模型與力度：任務自己的設置（轉換計劃按環節給）優先，否則用全局設置。"""
        m = ((stt.read(d) or {}).get("models") or {}).get(role) or {}
        model = m.get("model") if isinstance(m.get("model"), str) and MODEL_RE.fullmatch(m["model"]) else self.cfg.model
        effort = m.get("effort") if m.get("effort") in EFFORTS else self.cfg.effort
        return model, effort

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

    def _verified_source_bytes(self, d: Path, capture: dict) -> bytes:
        """Verify the archive and the exact prepared copy registered at import."""
        from ..inbox.ingest import IngestError, SourceArchive

        try:
            raw = SourceArchive(self.data_dir / "source_archive").verify(capture.get("archive"))
        except IngestError as exc:
            raise FlowError(409, f"原始來源封存驗證失敗：{exc}") from None
        digest = hashlib.sha256(raw).hexdigest()
        if (digest != capture.get("raw_sha256")
                or capture.get("received_utf8_sha256", digest) != digest):
            raise FlowError(409, "原始來源封存摘要不一致，請核對原件")
        primary = d / stt.SOURCE_DIR / stt.ORIGINAL_NAME
        if primary.parent.is_symlink() or primary.is_symlink() or not primary.is_file():
            raise FlowError(409, "原始來源的安全副本不存在，請核對原件")
        try:
            if primary.stat().st_size != capture.get("prepared_size_bytes"):
                raise FlowError(409, "已準備來源在導入後改變，請核對原件")
            current = primary.read_bytes()
        except OSError:
            raise FlowError(409, "讀取已準備來源失敗，請核對原件") from None
        if (len(current) != capture.get("prepared_size_bytes") or
                hashlib.sha256(current).hexdigest() != capture.get("prepared_sha256")):
            raise FlowError(409, "已準備來源在導入後改變，請核對原件")
        return raw

    def _copy_safe_sources(self, d: Path, dst: Path) -> tuple[set[str], list[dict]]:
        """Stage only sanitized UTF-8 source text; never copy archived raw bytes."""
        from ..inbox.claims import scrub
        from ..inbox.dependencies import COT_LABEL

        st = stt.read(d) or {}
        capture = st.get("source_capture")
        primary_override = None
        cot_verified_primary = False     # 收件原件的 COT 依賴剛按資格清單逐鍵核實且綁定未變
        if isinstance(capture, dict):
            receipt = capture.get("archive")
            raw = self._verified_source_bytes(d, capture)
            # Recompute the one-idea/manual-safe view from the immutable archive.
            if capture.get("kind") == "manual":
                try:
                    raw_text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    raise FlowError(409, "手動來源封存不是 UTF-8，已阻止重試") from None
                expected = stt.check_text(scrub(raw_text), int(self.cfg.upload_max_kb) * 1024)
                from ..inbox.dependencies import COT_LABEL as _COT_LABEL
                cot = _manual_cot_gate(raw_text, expected)
                if cot.get("blocked") is True:
                    raise FlowError(422, f"{cot.get('label') or _COT_LABEL}：{cot.get('reason')}")
                primary_override = expected
            elif capture.get("kind") == "inbox":
                from ..inbox import extract, packet, render, scan
                source_ref = {"key": capture.get("key"), "fingerprint": capture.get("fingerprint")}
                group, idea_id = str(source_ref["key"]).rsplit(":", 1)
                blocks = extract.extract_bytes(raw, receipt.get("suffix"))
                parsed_text = extract.blocks_to_text(blocks)
                parsed_sha = hashlib.sha256(parsed_text.encode("utf-8")).hexdigest()
                if parsed_sha != capture.get("normalized_sha256"):
                    raise FlowError(409, "收件原件與封存解析摘要不一致，已阻止重試")
                parsed = packet.parse(blocks)
                video_id, _ = scan.file_video_id(Path(receipt.get("filename") or ""), parsed)
                if (video_id or f"doc-{parsed_sha[:10]}") != group:
                    raise FlowError(409, "封存原件的 inbox key 不一致，已阻止重試")
                ideas = [idea for idea in parsed.get("ideas", []) if idea.get("id") == idea_id]
                if len(ideas) != 1 or scan.idea_fingerprint(parsed, ideas[0]) != capture.get("fingerprint"):
                    raise FlowError(409, "封存原件的想法 fingerprint 不一致，已阻止重試")
                cot = __import__("fx.inbox.dependencies", fromlist=["classify_idea"]).classify_idea(ideas[0], parsed)
                cot_required = cot.get("label") == COT_LABEL
                if cot.get("blocked") is True:
                    from ..inbox import cot_eligibility
                    try:
                        cot = cot_eligibility.apply_dependency(cot, key=source_ref["key"],
                            fingerprint=capture.get("fingerprint"), idea=ideas[0], packet=parsed,
                            manifest=cot_eligibility.load_manifest())
                    except cot_eligibility.CotEligibilityError:
                        pass
                from ..inbox.service import Inbox
                cot = Inbox._retail_gate(cot, ideas[0], parsed, required=cot_required)
                if cot.get("blocked") is True:
                    raise FlowError(422, f"{cot.get('label') or COT_LABEL}：{cot.get('reason')}")
                if _json_canon(cot.get("cot_binding")) != _json_canon(capture.get("cot_binding")):   # 存檔後 tuple→list，內容須逐字相同
                    raise FlowError(409, "收件來源的 COT 授權綁定已變更，已阻止重試")
                cot_verified_primary = cot.get("cot_binding") is not None
                expected = None
                if parsed.get("material", {}).get("实际输入") == "我方自寫的策略測試說明。":
                    expected = render.render_user_authored_single_idea(parsed, ideas[0])
                if expected is None:
                    expected = render.render_source(parsed, ideas[0], video_id=video_id,
                        url=f"https://www.youtube.com/watch?v={video_id}" if video_id else None,
                        version=capture.get("version"), fingerprint=capture.get("fingerprint"),
                        source_path="")
                expected = scrub(expected)
                primary_override = expected
            else:
                raise FlowError(409, "未知原始來源類型，已阻止重試")

        src = d / stt.SOURCE_DIR
        before = set()
        if not src.is_dir() or src.is_symlink():
            return before, []
        dst.mkdir(parents=True, exist_ok=True)
        audit_rows = []
        for path in sorted(src.iterdir()):
            if path.is_symlink() or not path.is_file() or path.suffix.lower() not in (".md", ".markdown", ".txt"):
                continue
            data = path.read_bytes()
            try:
                text = primary_override if path.name == stt.ORIGINAL_NAME and primary_override is not None else data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            safe = scrub(text)
            if cot_verified_primary and (path.name == stt.ORIGINAL_NAME or path.name.startswith("裁定-")):
                # 已核准的 COT 依賴改由寫實現的 COT 契約與證據檢查把關；裁定檔（平台補完說明或用戶裁定）
                # 談到 COT 是預期的。其他另加的來源檔照舊攔
                cot = {"blocked": False}
            else:
                cot = _manual_cot_gate(text, safe)
            if cot.get("blocked") is True:
                raise FlowError(422, f"{cot.get('label') or COT_LABEL}：{cot.get('reason')}")
            target = dst / path.name
            target.write_text(safe, encoding="utf-8")
            before.add(path.name)
            audit_rows.append({"name": path.name, "staged_size_bytes": target.stat().st_size,
                               "staged_sha256": hashlib.sha256(safe.encode("utf-8")).hexdigest(),
                               "archive_sha256": capture.get("raw_sha256") if path.name == stt.ORIGINAL_NAME and capture else None,
                               "reprocessed_from_archive": bool(path.name == stt.ORIGINAL_NAME and primary_override is not None)})
        return before, audit_rows

    # 角色一：寫規則單、併入裁定
    def _role1(self, d: Path, step: str, task_fn, *, fix_only: bool = False) -> str | None:
        code = d.name
        rec, log_dir = self._new_step(d, step)
        base, ws = self._prepare(d, step, log_dir)
        try:
            wd = ws / "strategies" / code
            try:
                before, audit_rows = self._copy_safe_sources(d, wd / stt.SOURCE_DIR)
                rec["ai_source_materials"] = audit_rows
            except FlowError as exc:
                self._finish_step(d, rec, state="error", note=exc.message, last_step=step)
                return None
            if (d / "規則單.md").is_file():
                shutil.copyfile(d / "規則單.md", wd / "規則單.md")
            self._ws_common_docs(ws)
            (ws / "config").mkdir()
            shutil.copyfile(ROOT / "config" / "symbols.yaml", ws / "config" / "symbols.yaml")
            task = task_fn(sorted(before))
            st_now = stt.read(d) or {}
            capture_now = st_now.get("source_capture") if isinstance(st_now.get("source_capture"), dict) else {}
            if capture_now.get("kind") == "inbox" and capture_now.get("cot_binding") is not None:
                # 2026-11-22：此想法的 COT 依賴已逐鍵核實（綁定剛在 _copy_safe_sources 重新核對），寫規則單時告知可用
                (wd / "COT_REQUIREMENTS.json").write_text(
                    json.dumps(capture_now["cot_binding"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                task += ("\n\n## 已核准 COT 資料（本策略可用）\n"
                         f"引擎已接入此想法所需的 CFTC COT 報告，契約見 `strategies/{code}/COT_REQUIREMENTS.json`"
                         "（合約代碼、報告類型、類別、欄位、最少歷史報告數均已按原作者逐鍵核准）。"
                         "COT 條件照原文寫成規則，不要列為「引擎做不到」；只能使用契約內的 requirement 與欄位，"
                         "報告何時可用由引擎按官方發布時間綁定（發布後的下一個紐約交易時段開盤起才可用），規則只寫「最近一份已可用報告」，"
                         "不得改用其他指標或品種推斷替代。契約沒涵蓋的 COT 用法仍寫進未決問題或引擎做不到。\n")
            allow = [f"Edit(strategies/{code}/規則單.md)", f"Edit(strategies/{code}/來源/**)",
                     f"Bash(python -m fx strategy lint {code})", f"Bash(python -m fx strategy lint {code} --json)"]
            prof = sandbox.tool_profile(ws, with_data=False) if self.cfg.os_sandbox else None
            fix_only = fix_only and (wd / "規則單.md").is_file()
            res = self._call(d, "sheet", step, task, base, ws, log_dir, allow, prof, sheet_material=fix_only)
            self._usage(rec, res)
            if res.outcome != "ok":
                return self._fail_provider(d, rec, res, step)
            notes = []
            block = prompts.parse_result_block(res.result_text) or {}
            status = block.get("status")
            if status == "tool_blocked" or res.material_read is False:
                rec["failure_kind"] = "tool_blocked"
                if fix_only:
                    rec["fix_only"] = True
                note = "生成工具未成功讀取本步來源或未能完成工具操作，請查看步驟日誌。"
                extra = {}
                if fix_only and status != "tool_blocked" and st_now.get("resume_state") == "sheet_failed" \
                        and st_now.get("ruling_mode") != "ai":
                    # 修錯重跑只是被「沒讀材料」的偵測判成受阻，不算用掉那唯一一次自動重試。
                    try:
                        used = int(st_now.get("auto_retries") or 0)
                    except (TypeError, ValueError):
                        used = 0
                    if used > 0:
                        extra["auto_retries"] = used - 1
                self._finish_step(d, rec, state="error", note=note, last_step=step, gap_reasons=[], **extra)
                return None
            if status in ("data_gap", "engine_gap"):
                self._finish_source_gap(d, step, rec, block, wd / stt.SOURCE_DIR, audit_rows, res, st_now)
                return None
            wrote_sheet = _safe_copy_text(wd / "規則單.md", d / "規則單.md")
            if not wrote_sheet:
                self._finish_step(d, rec, state="sheet_failed", note="沒有產出規則單（或文件不是文本）",
                                  last_step=step)
                return None
            # 新規則單落盤後，舊的 strategy.py 和它的校驗、抽查都是按舊規則單做的：先封存，
            # 規則單只按規則單本身的規則判；代碼與規則單的對照留給下一步寫實現之後的 lint。
            try:
                moved = self._supersede_impl(d, rec, step)
            except (OSError, ValueError) as e:
                self._finish_step(d, rec, state="error", note=f"新規則單已寫入，但封存舊實現失敗：{e}",
                                  last_step=step)
                return None
            if moved:
                rec["superseded"] = moved
                notes.append(f"舊實現（{'、'.join(moved['files'])}）是按舊規則單寫的，已封存到 {moved['dir']}，"
                             "接下來重新寫實現")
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

    def _supersede_impl(self, d: Path, rec: dict, step: str) -> dict | None:
        """把按舊規則單做的實現產物整體移到 `.versions/superseded/<這一步的日誌目錄名>/`（移動，不刪；之後照常入 git）。

        移走的是 strategy.py、校驗記錄.json、抽查/（存在哪個移哪個）；凍結.json 屬於凍結歷史，不動。
        流程狀態裡依附舊實現的校驗、抽查結論和重寫提示一併清掉，免得它們跟新規則單一起走到凍結。
        """
        from ..stratgen.freeze import VERIFY_NAME
        from ..stratgen.sheet import CODE_NAME
        code = d / CODE_NAME
        if not (code.exists() or code.is_symlink()):
            return None                     # 還沒有實現（第一次寫規則單）：什麼都不動，與以前一樣
        names = [n for n in (CODE_NAME, VERIFY_NAME, REVIEW_DIR) if (d / n).exists() or (d / n).is_symlink()]
        versions = d / ".versions"
        parent = versions / SUPERSEDED_DIR
        for p in (versions, parent):
            if p.is_symlink() or (p.exists() and not p.is_dir()):
                raise ValueError(f"封存目錄 {p.relative_to(d)} 不是一般目錄")
        parent.mkdir(parents=True, exist_ok=True)
        dest = parent / rec["log"]
        k = 1
        while dest.exists() or dest.is_symlink():
            k += 1
            dest = parent / f"{rec['log']}-{k}"
        st = stt.read(d) or {}
        info = {"dir": str(dest.relative_to(d)), "files": names}
        temp = Path(tempfile.mkdtemp(prefix=f".{dest.name}.tmp-", dir=parent))
        (temp / SUPERSEDED_NOTE).write_text(json.dumps({
            "reason": f"「{stt.STEPS.get(step, step)}」產出了新規則單，這些是按舊規則單寫的實現及其校驗、抽查",
            "step": step, "step_n": rec.get("n"), "time": stt.now_iso(), "files": names,
            "verify_before": st.get("verify"), "review_before": st.get("review"),
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        # 逐個 rename（同一文件系統，原子）；中途失敗的話已移的文件留在臨時目錄裡，仍可找回。
        for n in names:
            os.replace(d / n, temp / n)
        os.replace(temp, dest)
        stt.update(d, verify=None, review=None, rerun_note=None, repair_pending_verify=False,
                   repair_pending_impl=False, repair_verify_range=None)
        return info

    def _finish_source_gap(self, d, step, rec, block, sources, audit_rows, result, st):
        # Decide before accepting any generated artefacts or launching implementation/verification.
        reasons = block.get("reasons")
        why = [r.strip()[:500] for r in reasons if isinstance(r, str) and r.strip()][:10] if isinstance(reasons, list) else []
        evidence = None
        if block["status"] == "data_gap":
            evidence, issue = data_gap.check(block, sources, audit_rows, result.read_sources, st.get("symbol") or "EURUSD")
            if issue:
                why = [issue]
                rec["failure_kind"] = "unconfirmed_data_gap"
            else:
                why = [evidence["required_for"] + "；" + evidence["no_equivalent_reason"]]
                rec["data_gap"] = evidence
        skip = evidence is not None and st.get("ruling_mode") == "ai"
        note = "必要資料未提供，已跳過" if skip else "需要人工裁定"
        self._finish_step(d, rec, state="skipped" if skip else "engine_gap",
                          note=f"{note}：" + "；".join(why or ["請確認規則和可用資料"]),
                          last_step=step, gap_reasons=why, data_gap=evidence, review=None,
                          repair_pending_impl=False, repair_pending_verify=False, repair_verify_range=None)

    def _judge_sheet(self, d: Path, rec: dict, step: str, notes: list[str]) -> str | None:
        lint = self.tools.lint(d)
        extra = ("；" + "；".join(notes)) if notes else ""
        st = stt.read(d) or {}
        ai = st.get("ruling_mode") == "ai"
        if not lint["ok"]:
            self._finish_step(d, rec, state="sheet_failed", note=f"規則單有 {len(lint['errors'])} 個錯誤{extra}",
                              lint=lint, last_step="sheet")
            return None
        if lint["open_questions"] and ai:
            n = len(lint["open_questions"])
            if int(st.get("ai_fill_rounds") or 0) < 1:
                f = qs.write_ruling(d, prompts_ai_fill_doc(n))
                self._finish_step(d, rec, state="running", note=f"AI 補完模式下仍有 {n} 個未決問題，自動再併入一次批量授權{extra}",
                                  lint=lint, last_step="ruling", running_step="ruling", pending_ruling=f.name,
                                  pending_extra=None, ai_fill_rounds=int(st.get("ai_fill_rounds") or 0) + 1)
                return "ruling"
            self._finish_step(d, rec, state="sheet_failed",
                              note=f"AI 補完模式下補了一次仍有 {n} 個未決問題（規則單未通過；可以在詳情頁逐題裁定）{extra}",
                              lint=lint, last_step=step)
            return None
        if lint["open_questions"]:
            lv = lint["question_levels"] or {}
            self._finish_step(d, rec, state="awaiting_ruling",
                              note=f"未決問題 {len(lint['open_questions'])} 個，其中必答 {len(lv.get('必答', []))} 個{extra}",
                              lint=lint, last_step=step)
            return None
        self._finish_step(d, rec, state="running", note=f"規則單通過，沒有未決問題{extra}", lint=lint,
                          last_step="impl", running_step="impl", data_gap=None, gap_reasons=[])
        return "impl"

    def _step_sheet(self, d: Path):
        st = stt.read(d) or {}
        st_lint = st.get("lint") or {}
        errs = st_lint.get("errors") if (d / "規則單.md").is_file() and st_lint and not st_lint.get("ok") else None
        # 只把規則單自己的錯誤交給寫規則單的人；strategy.py 的錯誤（舊實現與規則單對不上）不是規則單要改的，
        # 舊實現在這一步產出新規則單後會被封存、重寫。
        errs = [e for e in errs if not str(e).startswith("strategy.py")] or None if errs else None
        ai = st.get("ruling_mode") == "ai"
        return self._role1(d, "sheet", lambda srcs: prompts.task_sheet(d.name, st.get("symbol") or "EURUSD",
                                                                         st.get("tf_hint"), srcs, errs, ai_fill=ai,
                                                                         today=_today()),
                           fix_only=bool(errs))

    def _step_ruling(self, d: Path):
        st = stt.read(d) or {}
        f = st.get("pending_ruling")
        if not f or not (d / stt.SOURCE_DIR / f).is_file():
            rec, _ = self._new_step(d, "ruling")
            self._finish_step(d, rec, state="error", note="找不到裁定文件", last_step="ruling")
            return None
        if not (d / "規則單.md").is_file():
            # An early data/engine gap may have stopped before a first sheet existed.
            def first_sheet(srcs):
                task = prompts.task_sheet(d.name, st.get("symbol") or "EURUSD", st.get("tf_hint"), srcs,
                                          ai_fill=st.get("ruling_mode") == "ai", today=_today())
                return task + f"\n請將最新裁定 strategies/{d.name}/來源/{f} 的交易條件併入規則單，建立第一份規則單。\n"
            return self._role1(d, "ruling", first_sheet)
        ai = st.get("ruling_mode") == "ai" and _is_ai_fill_file(d / stt.SOURCE_DIR / f)
        return self._role1(d, "ruling", lambda srcs: prompts.task_ruling(d.name, f, st.get("pending_extra"), ai_fill=ai,
                                                                           today=_today()))

    # 角色二：寫實現
    def _step_impl(self, d: Path):
        code = d.name
        st = stt.read(d) or {}
        try:
            # Legacy/imported states may be resumed directly at implementation;
            # re-check source and the written sheet before launching an AI worker.
            with tempfile.TemporaryDirectory(prefix="fx-source-gate-") as scratch:
                self._copy_safe_sources(d, Path(scratch) / "來源")
            sheet = d / "規則單.md"
            if sheet.is_file() and not sheet.is_symlink():
                from ..inbox.claims import scrub
                from ..inbox.dependencies import COT_LABEL
                sheet_text = sheet.read_text(encoding="utf-8")
                capture = st.get("source_capture") if isinstance(st.get("source_capture"), dict) else {}
                if capture.get("kind") == "inbox" and capture.get("cot_binding") is not None:
                    # 上面 _copy_safe_sources 已重新核實綁定；規則單寫到 COT 是預期的，實現須宣告同一 COT_REQUIREMENTS
                    result = {"blocked": False}
                else:
                    result = _manual_cot_gate(sheet_text, scrub(sheet_text))
                if result.get("blocked") is True:
                    raise FlowError(422, f"{result.get('label') or COT_LABEL}：{result.get('reason')}")
        except (FlowError, OSError, UnicodeError, ValueError) as exc:
            rec, _ = self._new_step(d, "impl")
            message = exc.message if isinstance(exc, FlowError) else str(exc)
            self._finish_step(d, rec, state="error", note=message, last_step="impl")
            return None
        if st.get("repair_pending_impl"):
            stt.update(d, repair_pending_impl=False)
            st["repair_pending_impl"] = False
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
            cot_binding = ((st.get("source_capture") or {}).get("cot_binding")
                           or (st.get("origin") or {}).get("cot_binding"))
            if cot_binding is not None:
                (wd / "COT_REQUIREMENTS.json").write_text(
                    json.dumps(cot_binding, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                # 工作目錄裡的 lint / verify 要認得這份契約：loader、verify 從任務目錄的流程狀態讀綁定。
                # 只放核實綁定所需的收件憑據，不帶其他流程記錄。
                capture = st.get("source_capture") if isinstance(st.get("source_capture"), dict) else None
                ws_state = {"source_capture": capture,
                            "origin": {"cot_binding": (st.get("origin") or {}).get("cot_binding")}}
                (wd / stt.STATE_NAME).write_text(json.dumps(ws_state, ensure_ascii=False, indent=1) + "\n",
                                                 encoding="utf-8")
                shutil.copyfile(COT_API_DOC, ws / "docs" / "策略生成" / COT_API_DOC.name)
                task += ("\n\n## 已核准 COT 資料契約\n"
                         "只能按 `COT_REQUIREMENTS.json` 的原作者逐鍵核准契約實作；"
                         "在 Strategy 類上宣告完全相同的 `COT_REQUIREMENTS`。"
                         "此任務的 `ctx` 另有唯讀的 `ctx.cot`（`src/fx/backtest/strategy.py` 的 Context 裡看不到它，"
                         f"由引擎在加載時包上；lint 只在宣告了 `COT_REQUIREMENTS` 時放行），用法見 `docs/策略生成/{COT_API_DOC.name}`。"
                         "每個策略決策都必須透過 `ctx.cot.as_of(requirement_id)` 或有界的"
                         "`ctx.cot.history(requirement_id, lookback_reports=N)` 取得實際報告；"
                         "時間由引擎 `ctx.now` 綁定，發布時間必須早於決策時間。"
                         "不得用品種推斷 CFTC 合約、不得用其他指標或 AI 文字替代 COT，"
                         "不得省略任何已核准 requirement。\n")
            allow = [f"Edit(strategies/{code}/strategy.py)",
                     f"Bash(python -m fx strategy lint {code})", f"Bash(python -m fx strategy lint {code} --json)",
                     f"Bash(python -m fx strategy verify {code} --start {s0} --end {e0})",
                     f"Bash(python -m fx strategy verify {code})"]
            prof = sandbox.tool_profile(ws, with_data=True, data_dir=getattr(self.tools, "data_dir", None)) \
                if self.cfg.os_sandbox else None
            res = self._call(d, "impl", "impl", task, base, ws, log_dir, allow, prof)
            self._usage(rec, res)
            if res.outcome != "ok":
                return self._fail_provider(d, rec, res, "impl")
            block = prompts.parse_result_block(res.result_text) or {}
            if block.get("status") == "blocked":
                issues = [str(x)[:2000] for x in (block.get("issues") or []) if str(x).strip()][:30] or \
                    ["寫實現的代理說規則單有歧義，但沒有列出具體問題"]
                self._finish_step(d, rec, state="impl_blocked", note=f"規則單有 {len(issues)} 處需要澄清",
                                  blocked_issues=issues, last_step="impl", rerun_note=None)
                return None
            if not _safe_copy_text(wd / "strategy.py", d / "strategy.py", generated_impl=True):
                self._finish_step(d, rec, state="impl_failed", note="沒有產出 strategy.py", last_step="impl")
                return None
            lint = self.tools.lint(d)
            if not lint["ok"]:
                self._finish_step(d, rec, state="impl_failed", note=f"格式檢查有 {len(lint['errors'])} 個錯誤",
                                  lint=lint, last_step="impl",
                                  rerun_note="上次交付的 strategy.py 沒通過 lint：\n" + "\n".join(f"- {e}" for e in lint["errors"][:40]))
                return None
            self._set_phase(d, "verify")
            try:
                ver = self.tools.verify(d, s0, e0)
            finally:
                self._set_phase(d, None)
            if not ver.get("passed"):
                bad = [f"{c['name']}：{c['detail']}" for c in ver.get("checks") or [] if not c.get("passed")]
                tool_outcome = ver.get("outcome")
                tool_state = "error" if tool_outcome in ("timeout", "output_limit", "launch_error", "unexpected_child") else "impl_failed"
                tool_note = ver.get("text") or "校驗沒有通過"
                self._finish_step(d, rec, state=tool_state, note=tool_note, lint=lint, verify=ver,
                                  last_step="impl", rerun_note=_verify_rerun_note("上次交付的 strategy.py", ver, bad, tool_note))
                return None
            note = "校驗區間零成交，已跳過成交抽查" if ver.get("n_trades") == 0 else \
                f"格式檢查、校驗通過，{ver.get('n_trades')} 筆成交"
            if ver.get("n_trades") == 0:
                # Zero trades pass verification but provide no trades to inspect.
                self._finish_step(d, rec, state="running", note=note,
                                  lint=lint, verify=ver, review=None, last_step="review", running_step="review", rerun_note=None,
                                  blocked_issues=[])
                return "review"
            self._finish_step(d, rec, state="running", note=note,
                              lint=lint, verify=ver, review=None, last_step="review", running_step="review", rerun_note=None,
                              blocked_issues=[])
            return "review"
        finally:
            self._cleanup(base)

    def _manual_verify_failed(self, d, rec, issue, **details):
        rec["failure_kind"] = "manual_reverify"
        self._finish_step(d, rec, state="impl_blocked", last_step="verify",
                          note=f"按原規則單重新校驗未通過，請人工複審後再重驗。\n{issue}",
                          blocked_issues=[issue], rerun_note=None, manual_verify_range=None, **details)

    def _step_verify(self, d: Path):
        """Recheck the existing implementation after a repair or a confirmed manual sizing review."""
        st = stt.read(d) or {}
        rec, _ = self._new_step(d, "verify", uses_agent=False)
        manual_range = st.get("manual_verify_range")
        if manual_range is not None:
            from .sizing_review import valid_range
            if valid_range(manual_range) is None:
                raise ValueError("人工複審的原校驗期間無效")
            rec["manual_verify_range"] = manual_range
        lint = self.tools.lint(d)
        if not lint.get("ok"):
            note = f"格式檢查有 {len(lint.get('errors') or [])} 個錯誤"
            if manual_range:
                self._manual_verify_failed(d, rec, note, lint=lint)
            else:
                self._finish_step(d, rec, state="impl_failed", note=note, lint=lint, last_step="impl")
            return None
        old = st.get("verify") or {}
        rng = manual_range or st.get("repair_verify_range") or old.get("range")
        start, end = (rng[0], rng[1]) if isinstance(rng, list) and len(rng) == 2 else \
            (self.cfg.verify_start, self.cfg.verify_end)
        self._set_phase(d, "verify")
        try:
            ver = self.tools.verify(d, start, end)
        finally:
            self._set_phase(d, None)
        if not ver.get("passed"):
            tool_note = ver.get("text") or "校驗沒有通過"
            if manual_range:
                self._manual_verify_failed(d, rec, tool_note, lint=lint, verify=ver)
                return None
            bad = [f"{c.get('name')}：{c.get('detail')}" for c in ver.get("checks") or [] if not c.get("passed")]
            tool_outcome = ver.get("outcome")
            tool_state = "error" if tool_outcome in ("timeout", "output_limit", "launch_error", "unexpected_child") else "impl_failed"
            self._finish_step(d, rec, state=tool_state, note=tool_note, lint=lint, verify=ver,
                              last_step="impl", rerun_note=_verify_rerun_note("手動修改後的 strategy.py", ver, bad, tool_note))
            return None
        note = "校驗區間零成交，已跳過成交抽查" if ver.get("n_trades") == 0 else \
            f"格式檢查、校驗通過，{ver.get('n_trades')} 筆成交"
        self._finish_step(d, rec, state="running", note=note, lint=lint, verify=ver, review=None, last_step="review",
                          running_step="review", rerun_note=None, blocked_issues=[], repair_pending_verify=False,
                          repair_verify_range=None, **({"manual_verify_range": None} if manual_range else {}))
        return "review"

    @staticmethod
    def _verification_sizing_issue(d: Path, st: dict) -> str | None:
        from ..stratgen.freeze import read_verify
        from ..stratgen.sizing import verification_sizing_issue
        for receipt in (st.get("verify"), read_verify(d)):
            if receipt is not None and not isinstance(receipt, dict):
                return "校驗記錄格式無效，請核對設定並重新校驗"
            if issue := verification_sizing_issue(d, receipt):
                return issue
        return None

    def _wait_for_sizing_verification(self, d, rec, issue):
        rec["failure_kind"] = "verification_sizing"
        self._finish_step(d, rec, state="impl_blocked", note=issue, last_step="verify",
                          blocked_issues=[issue], review=None, repair_pending_verify=False)

    # 角色三：抽查
    def _step_review(self, d: Path):
        code = d.name
        st = stt.read(d) or {}
        ver = st.get("verify") or {}
        if ver.get("passed") and (issue := self._verification_sizing_issue(d, st)):
            rec, _ = self._new_step(d, "review", uses_agent=False)
            self._wait_for_sizing_verification(d, rec, issue)
            return None
        cot_binding = ((st.get("source_capture") or {}).get("cot_binding")
                       or (st.get("origin") or {}).get("cot_binding"))
        cot_evidence = None
        if ver.get("cot_evidence_sha256"):
            from .tools import _evidence_sha
            try:
                rec_doc = json.loads((d / "校驗記錄.json").read_text(encoding="utf-8"))
                cot_evidence = rec_doc.get("cot_evidence") if isinstance(rec_doc, dict) else None
            except (OSError, ValueError):
                cot_evidence = None
            if cot_evidence is not None and _evidence_sha(cot_evidence) != ver["cot_evidence_sha256"]:
                cot_evidence = None          # 校驗記錄在校驗後被改過，不認
        if cot_binding is not None:
            from ..data.cot_context import validate_cot_evidence
            if not validate_cot_evidence(cot_evidence, cot_binding, require_actions=True):
                rec, _ = self._new_step(d, "review", uses_agent=False)
                self._finish_step(d, rec, state="impl_failed",
                                  note="校驗缺少可對照成交訊號的逐決策 COT 使用證據，不能抽查或凍結",
                                  last_step="impl")
                return None
        elif ver.get("cot_evidence_sha256") or ver.get("cot_evidence") is not None:
            rec, _ = self._new_step(d, "review", uses_agent=False)
            self._finish_step(d, rec, state="impl_failed",
                              note="校驗回傳未經來源核准的 COT 證據，不能抽查或凍結",
                              last_step="impl")
            return None
        if not ver.get("passed"):
            rec, _ = self._new_step(d, "review", uses_agent=False)
            self._finish_step(d, rec, state="impl_failed", note="還沒有通過校驗，不能抽查", last_step="impl")
            return None
        if self._verified_zero_trades(st):
            rec, _ = self._new_step(d, "review", uses_agent=False)
            return self._after_review(d, rec, {"skipped": True,
                                                "overall": "校驗區間零成交，已跳過成交抽查",
                                                "verdicts": []},
                                      "校驗區間零成交，已跳過成交抽查")
        if not isinstance(ver.get("n_trades"), int) or isinstance(ver.get("n_trades"), bool) or ver["n_trades"] < 0:
            rec, _ = self._new_step(d, "review", uses_agent=False)
            self._finish_step(d, rec, state="impl_failed", note="校驗結果缺少有效成交數，請重跑實現校驗", last_step="impl")
            return None
        rec, log_dir = self._new_step(d, "review")
        try:
            self._set_phase(d, "sample")
            try:
                rng = ver.get("range")
                start, end = (rng[0], rng[1]) if isinstance(rng, list) and len(rng) == 2 else \
                    (self.cfg.verify_start, self.cfg.verify_end)
                sample = self.tools.sample(d, int(self.cfg.sample_n), start, end)
            finally:
                self._set_phase(d, None)
        except Exception as e:                                      # noqa: BLE001
            self._finish_step(d, rec, state="error", note=f"抽樣失敗：{e}", last_step="review")
            return None
        provider, _, _, _, _ = self._execution(d, "review", self._running.get(code))
        base, ws = self._prepare(d, "review", log_dir)
        try:
            wd = ws / "strategies" / code
            shutil.copyfile(d / "規則單.md", wd / "規則單.md")
            if cot_binding is not None:
                (wd / "COT_REQUIREMENTS.json").write_text(
                    json.dumps(cot_binding, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                (wd / "COT_RUNTIME_EVIDENCE.json").write_text(
                    json.dumps(cot_evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            (wd / "抽查").mkdir()
            shutil.copyfile(sample, wd / "抽查" / sample.name)
            evidence_files = [sample.with_suffix(suffix) for suffix in (".json", ".npz")]
            evidence_present = any(path.exists() or path.is_symlink() for path in evidence_files)
            if provider == "codex" or evidence_present or "verification_sizing" in ver:
                # Codex requires the evidence bundle; Claude gets it when the sample
                # builder provides it. Legacy samples without sidecars remain valid.
                for src in evidence_files:
                    if src.is_symlink() or not src.is_file() or src.stat().st_size > 128 * 1024 * 1024:
                        self._finish_step(d, rec, state="review_failed",
                                          note=f"缺少有效抽查證據附件 {src.name}，或附件超過 128 MiB",
                                          review={"sample": sample.name, "verdicts": [], "overall": "抽查數據附件缺少或無效"},
                                          last_step="review")
                        return None
                    shutil.copyfile(src, wd / "抽查" / src.name)
                manifest_error = review_calc.validate_manifest(wd / "抽查" / sample.name)
                if not manifest_error and "verification_sizing" in ver:
                    manifest = json.loads((wd / "抽查" / evidence_files[0].name).read_text(encoding="utf-8"))
                    context = manifest.get("platform_context")
                    if not isinstance(context, dict) or context.get("verification_sizing") != ver["verification_sizing"]:
                        self._wait_for_sizing_verification(d, rec, "抽樣資料的基礎倉位與校驗記錄不一致，請核對設定並重新校驗")
                        return None
                if manifest_error:
                    self._finish_step(d, rec, state="review_failed", note=manifest_error,
                                      review={"sample": sample.name, "verdicts": [], "overall": manifest_error},
                                      last_step="review")
                    return None
            (ws / "引擎統一行為.md").write_text(prompts.engine_behaviour(), encoding="utf-8")
            (ws / "calc").mkdir()
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            report = f"抽查報告-{stamp}.md"
            # Codex gets no execution shim. Let it propose one fixed script; the platform
            # validates and executes it in the calc-only OS profile before asking for verdicts.
            codex_review = provider == "codex"
            input_snapshot = None
            if codex_review:
                try:
                    input_snapshot = review_calc.snapshot_inputs(ws, code, sample.name)
                except ValueError as e:
                    self._finish_step(d, rec, state="review_failed", note=str(e),
                                      review={"sample": sample.name, "verdicts": [], "overall": "抽查輸入不完整"},
                                      last_step="review")
                    return None
                _, _, audit_model, audit_effort, audit_agent = self._execution(d, "review", self._running.get(code))
                evidence_dir = log_dir / "calc-evidence"
                evidence_dir.mkdir(parents=True, exist_ok=True)
                (evidence_dir / "inputs.json").write_text(json.dumps({
                    "code": code, "sample": sample.name, "range": ver.get("range"),
                    "provider": provider, "agent": audit_agent, "model": audit_model,
                    "effort": audit_effort, "inputs": input_snapshot,
                }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            def inputs_unchanged():
                try:
                    return review_calc.snapshot_inputs(ws, code, sample.name) == input_snapshot
                except ValueError:
                    return False

            task = review_calc.prepare_task(code, sample.name) if codex_review else prompts.task_review(code, sample.name, report)
            if cot_binding is not None:
                if cot_binding.get("release_time_policy") == "ny_next_session_open_v1":
                    release_check = (
                        "本綁定使用 release_time_policy=ny_next_session_open_v1。對 `發布時刻保守估計`，"
                        "effective opening 是來源核實的紐約日期結束後第一個周日到周四 17:00（紐約時間）；"
                        "訊號時間等於或晚於該 effective opening 才可用。原始 available_at_utc 若有精確發布時刻，"
                        "仍須訊號嚴格晚於該時刻。所有 receipt/capture/correction 的 evidence_available_after_utc "
                        "也必須嚴格早於訊號時間。不可用下載時間代替發布時間，也不可忽略時間政策或證據欄位。"
                    )
                else:
                    release_check = (
                        "所選報告版本及來源 SHA 的 available_at_utc/available_after_utc 必須嚴格早於訊號時間；"
                        "資料來源不得以 release date 或下載時間替代發布時刻。"
                    )
                task += ("\n\n本策略依賴 COT。另讀 `strategies/" + code + "/COT_REQUIREMENTS.json` "
                         "及 `strategies/" + code + "/COT_RUNTIME_EVIDENCE.json`。"
                         "核對抽樣成交的訊號時間是否有相同 requirement id 的 action decision，並核對 "
                         + release_check + " 缺少可對應證據時，該成交標算不出來。")
            allow = ["Edit(calc/audit.py)"] if codex_review else ["Edit(calc/**)", f"Edit(strategies/{code}/抽查/{report})", "Bash(python calc/*)"]
            prof = sandbox.calc_profile(ws) if self.cfg.os_sandbox else None
            if codex_review:
                self._set_phase(d, "review_prepare")
            try:
                res = self._call(d, "review", "review", task, base, ws, log_dir, allow, prof, isolated=True)
            finally:
                if codex_review:
                    self._set_phase(d, None)
            self._usage(rec, res)
            if res.outcome != "ok":
                return self._fail_provider(d, rec, res, "review")
            calculation = None
            if codex_review:
                if not inputs_unchanged():
                    info = {"sample": sample.name, "verdicts": [], "overall": "準備階段改動了核算輸入"}
                    self._finish_step(d, rec, state="review_failed", note="抽查輸入在核算前被修改",
                                      review=info, last_step="review")
                    return None
                # 沙盒執行前先編譯（不執行）；語法錯誤給準備腳本的代理一次修正機會，每次的腳本和錯誤都留在 calc-evidence/。
                syntax_error = review_calc.syntax_check(ws, evidence_dir, 1)
                if syntax_error:
                    fix_log = log_dir / "review-prepare-fix"
                    fix_log.mkdir(parents=True, exist_ok=True)
                    fix_task = review_calc.prepare_task(code, sample.name,
                                                        correction=review_calc.correction_note(syntax_error))
                    self._set_phase(d, "review_prepare")
                    try:
                        res = self._call(d, "review", "review", fix_task, base, ws, fix_log, allow, prof, isolated=True)
                    finally:
                        self._set_phase(d, None)
                    self._usage(rec, res)
                    if res.outcome != "ok":
                        return self._fail_provider(d, rec, res, "review")
                    if not inputs_unchanged():
                        info = {"sample": sample.name, "verdicts": [], "overall": "語法修正階段改動了核算輸入"}
                        self._finish_step(d, rec, state="review_failed", note="抽查輸入在核算前被修改",
                                          review=info, last_step="review")
                        return None
                    syntax_error = review_calc.syntax_check(ws, evidence_dir, 2)
                    if syntax_error:
                        calculation = {"state": "syntax_error", "error": syntax_error, "attempts": 2}
                        info = {"sample": sample.name, "verdicts": [], "overall": "核算腳本兩次都沒有通過語法檢查，無法形成抽查結論",
                                "calculation": calculation}
                        self._finish_step(d, rec, state="review_failed",
                                          note=f"核算腳本語法錯誤（已給一次修正機會）：{syntax_error.splitlines()[-1][:300]}",
                                          review=info, last_step="review")
                        return None

                def calc_start(proc):
                    with self._lock:
                        if code in self._running:
                            self._running[code]["proc"] = proc

                def calc_cancelled():
                    with self._lock:
                        active = self._running.get(code)
                        return self._stopping or bool(active and active["cancel"])

                self._set_phase(d, "review_calc")
                try:
                    calculation = review_calc.run_script(
                        ws, log_dir / "calc-evidence", timeout_s=min(float(self.cfg.timeout_minutes) * 60, 300),
                        max_output_bytes=min(int(float(self.cfg.max_output_mb) * 1024 * 1024), 512 * 1024),
                        cancelled=calc_cancelled, on_start=calc_start)
                finally:
                    self._set_phase(d, None)
                if calculation.get("state") != "ok":
                    info = {"sample": sample.name, "verdicts": [], "overall": "平台計算未成功，無法形成抽查結論",
                            "calculation": calculation}
                    self._finish_step(d, rec, state="review_failed",
                                      note=f"平台計算失敗：{calculation.get('error', calculation.get('state'))}",
                                      review=info, last_step="review")
                    return None
                if not inputs_unchanged():
                    calculation = dict(calculation, state="input_changed", error="平台核算期間抽查輸入被修改")
                    info = {"sample": sample.name, "verdicts": [], "overall": calculation["error"], "calculation": calculation}
                    self._finish_step(d, rec, state="review_failed", note=calculation["error"],
                                      review=info, last_step="review")
                    return None
                review_calc.publish_evidence(ws, log_dir / "calc-evidence", calculation)
                calc_stdout = (log_dir / "calc-evidence" / "calc-stdout.txt").read_text(encoding="utf-8", errors="replace")
                sampled = review_calc.sampled_trade_ids(sample.read_text(encoding="utf-8"))
                output_error = review_calc.validate_output(calc_stdout, sampled)
                if output_error:
                    calculation = dict(calculation, state="incomplete", error=output_error)
                    info = {"sample": sample.name, "verdicts": [], "overall": output_error, "calculation": calculation}
                    self._finish_step(d, rec, state="review_failed", note=output_error,
                                      review=info, last_step="review")
                    return None
                task = review_calc.evidence_task(
                    code, sample.name, report,
                    calc_stdout,
                    (log_dir / "calc-evidence" / "calc-stderr.txt").read_text(encoding="utf-8", errors="replace"),
                    calculation["returncode"])
                allow = [f"Edit(strategies/{code}/抽查/{report})"]
                conclusion_log = log_dir / "review-conclusion"
                conclusion_log.mkdir(parents=True, exist_ok=True)
                self._set_phase(d, "review_conclusion")
                try:
                    res = self._call(d, "review", "review", task, base, ws, conclusion_log,
                                     allow, prof, isolated=True)
                finally:
                    self._set_phase(d, None)
                self._usage(rec, res)
                if res.outcome != "ok":
                    return self._fail_provider(d, rec, res, "review")
                if not inputs_unchanged():
                    info = {"sample": sample.name, "verdicts": [], "overall": "結論階段改動了核算輸入", "calculation": calculation}
                    self._finish_step(d, rec, state="review_failed", note="抽查輸入在結論階段被修改",
                                      review=info, last_step="review")
                    return None
                if not review_calc.verify_evidence_artifacts(ws, log_dir / "calc-evidence", calculation):
                    info = {"sample": sample.name, "verdicts": [], "overall": "結論階段改動了核算腳本或平台輸出", "calculation": calculation}
                    self._finish_step(d, rec, state="review_failed", note="抽查核算證據在結論階段被修改",
                                      review=info, last_step="review")
                    return None
            got = _safe_copy_text(wd / "抽查" / report, d / "抽查" / report)
            block = prompts.parse_result_block(res.result_text)
            if block is None and got:
                block = prompts.parse_result_block((d / "抽查" / report).read_text(encoding="utf-8"))
            raw_verdicts = (block or {}).get("trades")
            verdicts = []
            if isinstance(raw_verdicts, list):
                for t in raw_verdicts:
                    if isinstance(t, dict):
                        verdicts.append(_review_verdict(t))
            info = {"report": report if got else None, "sample": sample.name, "verdicts": verdicts,
                    "overall": str((block or {}).get("overall", ""))[:2000]}
            if calculation is not None:
                info["calculation"] = calculation
            # Match only stable trade IDs: sequence numbers are not unique identifiers.
            sample_text = sample.read_text(encoding="utf-8")
            sampled = review_calc.sampled_trade_ids(sample_text) if codex_review else [m.group(1).strip() for m in re.finditer(
                r"^## 第\s*\d+\s*筆（成交編號\s*([^，）]+)", sample_text, re.M)]
            valid_verdicts = all(v["verdict"] in ("符合", "不符合", "算不出來") for v in verdicts)
            returned = [v["trade"].strip() for v in verdicts]
            structure_ok = isinstance(raw_verdicts, list) and len(raw_verdicts) == len(verdicts)
            coverage_ok = (structure_ok and bool(sampled) and
                           len(returned) == len(sampled) and len(set(sampled)) == len(sampled) and
                           set(returned) == set(sampled))
            if not verdicts or not valid_verdicts or not coverage_ok:
                note = ("抽查結論格式不正確" if not structure_ok else
                        "抽查成交覆蓋不完整" if verdicts else "抽查沒有給出可讀的結論")
                self._finish_step(d, rec, state="review_failed", note=note,
                                  review=info, last_step="review")
                return None
            bad = [v for v in verdicts if v["verdict"] == "不符合"]
            if bad:
                self._finish_step(d, rec, state="review_mismatch", note=f"{len(bad)} 筆不符合規則單",
                                  review=info, last_step="review",
                                  rerun_note="抽查發現不符合規則單的成交：\n" + "\n".join(f"- 第 {v['trade']} 筆：{v['reason']}" for v in bad))
                return None
            unk = sum(1 for v in verdicts if v["verdict"] == "算不出來")
            if unk:
                unclear = [v for v in verdicts if v["verdict"] == "算不出來" and v.get("cause") == "規則含糊"]
                if unclear:
                    return self._review_unclear(d, rec, info, unk, unclear)
                self._finish_step(d, rec, state="review_failed",
                                  note=f"{unk} 筆成交算不出來，需完成核實後才能凍結",
                                  review=info, last_step="review")
                return None
            return self._after_review(d, rec, info, f"{len(verdicts)} 筆抽查均符合規則單")
        finally:
            self._cleanup(base)

    def _review_unclear(self, d: Path, rec: dict, info: dict, unk: int, unclear: list[dict]):
        """抽查有成交因規則含糊算不出來：停在 review_unclear 並列出條款。
        AI 補完模式由自動推進接手（共用補規則預算），人工模式等用戶補充裁定。"""
        issues = _review_unclear_issues(unclear)
        self._finish_step(d, rec, state="review_unclear",
                          note=(f"{unk} 筆成交算不出來，其中 {len(unclear)} 筆因規則含糊：" + "；".join(issues))[:6000],
                          review=info, last_step="review", blocked_issues=issues)
        return None

    # ── AI 補完模式的自動推進 ─────────────────────────────
    def ai_autopilot_on(self, st: dict) -> bool:
        cfg = getattr(self, "cfg", None)
        return (bool(getattr(cfg, "ai_autopilot", False)) and isinstance(st, dict)
                and st.get("ruling_mode") == "ai" and not st.get("recovery_hold"))

    def _ai_hold(self, d: Path, st: dict) -> bool:
        """舊倉位要用戶逐條確認的任務不自動推進（那是安全閘，不是小問題）。"""
        from . import sizing_review
        if sizing_review.manual_retry_range(st):
            return True
        steps = st.get("steps") or []
        last = steps[-1] if isinstance(steps, list) and steps and isinstance(steps[-1], dict) else {}
        if last.get("failure_kind") == "verification_sizing":
            return True
        ver = st.get("verify")
        return bool(isinstance(ver, dict) and ver.get("passed") and self._verification_sizing_issue(d, st))

    def ai_will_advance(self, st: dict, d: Path | None = None) -> bool:
        """這份任務停著，但自動推進會接手（給收件計劃等顯示「AI 自動處理中」）。"""
        if not self.ai_autopilot_on(st):
            return False
        try:
            d = d or self.code_dir(st.get("code"))
        except FlowError:
            return False
        if st.get("state") not in AI_AUTO_STATES:
            return self._auto_due(d, st)
        return True  # 倉位口徑不一致也由 AI 自動重新校驗，不再停下等人工複審。

    def _tunable_due(self, d: Path, st: dict) -> bool:
        """已凍結、參數全固定、還沒因轉調參失敗而停下的 AI 任務：要自動轉成可調參數版本（2026-12-08 裁定）。"""
        if not getattr(self.cfg, "ai_tunable_migration", False) or st.get("state") != "frozen":
            return False
        from ..stratgen.tunable import candidate_reason
        if candidate_reason(d) is None:
            return False
        blocked = st.get("tunable_blocked")
        if isinstance(blocked, dict):
            from ..stratgen.freeze import read_freeze
            current = (read_freeze(d) or {}).get("current") or {}
            if blocked.get("version") == current.get("version") and blocked.get("code_sha256") == current.get("code_sha256"):
                return False
        return True

    # 原文是非外匯市場（股票、指數、期貨、加密貨幣……）而被判「引擎做不到」跳過的任務（2026-12-08 用戶：K 線驅動的就能移植試跑）。
    _MARKET_PORT_RE = re.compile(
        r"股票|個股|个股|美股|股指|指數|指数|期貨|期货|加密|比特幣|比特币|BTC|ETH|標普|标普|S&P|Russell|納斯達克|纳斯达克|"
        r"納指|纳指|道瓊|道琼|成分|成份|單一\s*EURUSD|EURUSD\s*單品種|單品種|跨品種|非外匯|非外汇", re.I)

    def _market_port_due(self, st: dict) -> bool:
        """因原文市場不是外匯而跳過、還沒按新規則重寫過規則單的 AI 任務：自動從寫規則單重來一次。"""
        if st.get("state") != "skipped" or st.get("market_port_retry"):
            return False
        note = str(st.get("state_note") or "")
        return "引擎做不到" in note and bool(self._MARKET_PORT_RE.search(note))

    def _auto_due(self, d: Path, st: dict) -> bool:
        return self._tunable_due(d, st) or self._market_port_due(st)

    def _ai_decide(self, d: Path, st: dict, now: datetime | None = None, *, may_enqueue: bool = True):
        """停住的 AI 任務下一步：("enqueue", step, 欄位, 說明) / ("wait", None, 欄位, "") / ("eliminate", None, 欄位, 原因) / None。
        只讀狀態並產生決定；補規則時會先寫好裁定文件（來源只增不改）。may_enqueue=False（隊列已滿）時只做淘汰與等待。"""
        now = now or datetime.now(timezone.utc)
        s = st.get("state")
        if self._market_port_due(st):
            if not may_enqueue:
                return None
            return ("enqueue", "sheet", {"market_port_retry": True, "auto_next_at": None, "auto_retries": 0},
                    "原文不是外匯市場：按新規則把 K 線規則移植到本品種，重寫規則單（只自動重來一次）")
        if s == "frozen" and self._tunable_due(d, st):
            if not may_enqueue:
                return None
            # 新的一段自動處理：出錯重試預算從零算（生成階段留下的計數不沿用）。
            return ("enqueue", "tunable", {"auto_next_at": None, "auto_retries": 0, "tunable_blocked": None},
                    "參數全為固定值，按 2026-12-08 裁定自動轉成可調參數的新版本，之後調參再送篩")
        if s not in AI_AUTO_STATES:
            return None
        if s == "interrupted":
            # 平台重啟／關閉造成的中斷不是失敗：從同一步接著跑，不扣任何預算。
            step = self.next_step(st)
            if not step or not may_enqueue:
                return None
            return ("enqueue", step, {"auto_next_at": None},
                    f"平台重啟時中斷，自動從「{stt.STEPS.get(step, step)}」繼續")
        if self._ai_hold(d, st):
            # 舊校驗收據的倉位口徑與現行規則單不一致：AI 模式不等人工複審，按現行規則單在原區間重新校驗
            # （用戶 2026-12-08 裁定）。佔用出錯重試預算，用完即淘汰。
            tries = _count(st.get("auto_retries"))
            if tries >= FAIL_RETRY_MAX:
                return self._ai_eliminate(st, f"校驗倉位口徑與規則單不一致，已自動重新校驗 {tries} 次（上限 {FAIL_RETRY_MAX}）仍未解決")
            if not may_enqueue:
                return None
            return ("enqueue", "verify", {"auto_next_at": None, "_retry": True, "manual_verify_range": None},
                    f"校驗倉位口徑與現行規則單不一致，按規則單自動重新校驗（第 {tries + 1} 次，上限 {FAIL_RETRY_MAX}）")
        fill = _count(st.get("rule_fill_rounds"))

        def fill_or_eliminate(issues, source, why):
            if fill >= RULE_FILL_MAX_ROUNDS:
                return self._ai_eliminate(st, f"{why}；AI 補規則已用 {fill} 輪（上限 {RULE_FILL_MAX_ROUNDS}）仍未解決", issues)
            if not may_enqueue:
                return None
            k = fill + 1
            issues = issues or [why]
            f = qs.write_ruling(d, prompts_ai_fill_doc(len(issues), issues, source=source))
            return ("enqueue", "ruling",
                    {"pending_ruling": f.name, "pending_extra": "\n".join(f"- {x}" for x in issues),
                     "rule_fill_rounds": k, "blocked_issues": issues, "auto_next_at": None},
                    f"{why}，AI 補完後重新生成（補規則第 {k} 次，上限 {RULE_FILL_MAX_ROUNDS}）")

        if s in AI_FILL_STATES:
            issues = [str(x) for x in (st.get("blocked_issues") or []) if str(x).strip()][:30]
            if s == "awaiting_ruling" and not issues:
                issues = [str(q) for q in ((st.get("lint") or {}).get("open_questions") or [])][:30]
            source = {"impl_blocked": "impl", "review_unclear": "review"}.get(s, "questions")
            return fill_or_eliminate(issues, source, AI_FILL_STATES[s])
        if s == "review_mismatch":
            m = _count(st.get("mismatch_rounds"))
            if m < MISMATCH_REIMPL_MAX:
                if not may_enqueue:
                    return None
                return ("enqueue", "impl", {"mismatch_rounds": m + 1, "auto_next_at": None},
                        f"抽查不符，帶不符理由自動重寫實現（第 {m + 1} 次，上限 {MISMATCH_REIMPL_MAX}）")
            bad = [v for v in ((st.get("review") or {}).get("verdicts") or [])
                   if isinstance(v, dict) and v.get("verdict") == "不符合"]
            issues = [f"抽查判不符合：成交 #{v.get('trade')}：{v.get('reason')}" for v in bad][:30]
            return fill_or_eliminate(issues, "mismatch", f"抽查不符，重寫實現 {m} 輪仍不符")
        if s == "engine_gap":
            return self._ai_eliminate(st, "引擎做不到規則單的要求（AI 補完模式不等人工裁定）", st.get("gap_reasons"))
        # 出錯／沒結論：重試同一步，有退避
        tries = _count(st.get("auto_retries"))
        step = self.next_step(st)
        from ..stratgen.lint import NO_TUNABLE_MSG
        if s == "impl_failed" and any(NO_TUNABLE_MSG[:12] in str(e) for e in ((st.get("lint") or {}).get("errors") or [])):
            # 規則單沒有可調參數（2026-12-08 起的格式規則）是規則單的錯，寫實現改不了：回到寫規則單修正。
            step = "sheet"
        if step == "tunable" and (tries >= FAIL_RETRY_MAX or not may_enqueue):
            if tries < FAIL_RETRY_MAX:
                return None
            # 轉調參失敗不淘汰已凍結的原版：回到「已凍結」並記下原因，這個凍結版本不再自動重試。
            from ..stratgen.freeze import read_freeze
            current = (read_freeze(d) or {}).get("current") or {}
            why = (st.get("state_note") or stt.label(st))[:500]
            return ("wait", None, {"state": "frozen", "auto_next_at": None, "queued_step": None, "running_step": None,
                                   "state_note": f"轉調參已自動重試 {tries} 次仍未成功，原凍結版本保留：{why}",
                                   "tunable_blocked": {"version": current.get("version"),
                                                       "code_sha256": current.get("code_sha256"),
                                                       "reason": why, "at": stt.now_iso()}}, "")
        if tries >= FAIL_RETRY_MAX or not step:
            return self._ai_eliminate(st, f"{stt.label(st)}，已自動重試 {tries} 次（上限 {FAIL_RETRY_MAX}）仍未通過")
        backoff = list(self.cfg.ai_retry_backoff_s or [])
        wait_s = float(backoff[min(tries, len(backoff) - 1)]) if backoff else 0.0
        due = _parse_time(st.get("auto_next_at"))
        if wait_s > 0 and due is None:
            return ("wait", None, {"auto_next_at": (now + timedelta(seconds=wait_s)).isoformat(timespec="seconds")}, "")
        if (due is not None and now < due) or not may_enqueue:
            return None
        return ("enqueue", step, {"auto_next_at": None, "_retry": True},
                f"自動重試第 {tries + 1} 次（上限 {FAIL_RETRY_MAX}；上次：{(st.get('state_note') or stt.label(st))[:300]}）")

    @staticmethod
    def _ai_eliminate(st: dict, why: str, issues=None):
        last = str(st.get("state_note") or "")[:500]
        stage = stt.label(st)
        listed = [str(x)[:300] for x in (issues or []) if str(x).strip()][:10]
        note = f"已淘汰（停在「{stage}」）：{why}" + (f"。相關條款：{'；'.join(listed)}" if listed else "") + \
               (f"。最後的訊息：{last[:300]}" if last else "")
        return ("eliminate", None, {"state": "eliminated", "state_note": note[:3000], "auto_next_at": None,
                                    "running_step": None, "queued_step": None,
                                    "eliminated": {"stage": st.get("state"), "stage_label": stage, "reason": why,
                                                   "issues": listed, "last_note": last, "at": stt.now_iso()}}, note)

    def _ai_advance_locked(self, d: Path, st: dict | None = None, *, may_enqueue: bool = True) -> str | None:
        """持有 self._cv 時調用：按 _ai_decide 落地（排隊或改狀態）。回傳要提交的說明（調用者放鎖後 commit），或 None。"""
        if self._stopping or self.paused or d.name in self._active:
            return None
        st = st if st is not None else (stt.read(d) or {})
        if not self.ai_autopilot_on(st) or (st.get("state") not in AI_AUTO_STATES and not self._auto_due(d, st)):
            return None
        decision = self._ai_decide(d, st, may_enqueue=may_enqueue)
        if decision is None:
            return None
        kind, step, fields, note = decision
        if kind == "enqueue":
            retry = bool(fields.pop("_retry", False))
            st = stt.update(d, **fields)
            self._enqueue_locked(d, step, st, retry=retry, note=note)
            return None
        if kind == "wait":
            stt.update(d, **fields)
            return None
        stt.update(d, **fields)
        return "已淘汰"

    def ai_scan(self) -> list[str]:
        """掃描停住的 AI 任務並推進（啟動時與定期）。併發約束：隊列裡已有 max_parallel 項就不再排新的。"""
        if not self.cfg.ai_autopilot:
            return []
        gone = set(superseded())
        cands = []
        for d in stt.list_dirs(self.root):
            st = stt.read(d) or {}
            if d.name not in gone and self.ai_autopilot_on(st) and (
                    st.get("state") in AI_AUTO_STATES or self._auto_due(d, st)):
                cands.append(d)
        touched = []
        for d in cands:
            with self._cv:
                if self._stopping or self.paused:
                    break
                room = len(self._queue) < max(1, int(self.cfg.max_parallel))
                before = stt.read(d) or {}
                commit = self._ai_advance_locked(d, before, may_enqueue=room)
                if d.name in self._active or commit or (stt.read(d) or {}) != before:
                    touched.append(d.name)
            if commit:
                self._commit(d, commit)
        return touched

    def _ai_scanner(self):
        first = True
        while True:
            with self._cv:
                if not first and not self._stopping:
                    self._cv.wait(timeout=max(1.0, float(self.cfg.ai_scan_interval_s)))
                if self._stopping:
                    return
            first = False
            try:
                self.ai_scan()
            except Exception:                                       # noqa: BLE001 - 掃描失敗不影響隊列
                import logging
                logging.getLogger(__name__).exception("AI 任務自動推進掃描失敗")

    def _after_review(self, d: Path, rec: dict, info: dict, note: str):
        st = stt.read(d) or {}
        verification = st.get("verify") or {}
        if "verification_sizing" in verification:
            info["verification_sizing"] = verification["verification_sizing"]
        if self._finish_existing_freeze(d, rec, {**st, "review": info}, review=info):
            return None
        if st.get("auto_freeze"):
            self._finish_step(d, rec, state="running", note=note, review=info, last_step="freeze",
                              running_step="freeze")
            return "freeze"
        self._finish_step(d, rec, state="freezable", note=note, review=info, last_step="freeze")
        return None

    def _step_tunable(self, d: Path):
        """參數全固定的已凍結策略轉成可調參數版本（用戶 2026-12-08 裁定：調參是每個策略必經的一步）。

        兩次 AI：先由規則單代理只為「固定」參數給允許範圍（不改文件）；平台改參數表的範圍格、給 strategy.py
        加 RANGES，再由寫實現的代理只改參數處理（DEFAULTS 不准動）。在原校驗區間核對成交與原版逐筆相同後
        升版凍結（自然歸為 B 類，接上調優自動登記）。失敗則原版不動。
        """
        from ..stratgen import tunable
        from ..stratgen.freeze import read_freeze
        from ..stratgen.sheet import parse
        code = d.name
        if tunable.candidate_reason(d) is None:
            rec, _ = self._new_step(d, "tunable", uses_agent=False)
            self._finish_step(d, rec, state="frozen", note="已不是參數全固定的凍結版本，不需要轉調參", last_step=None)
            return None
        current = (read_freeze(d) or {}).get("current") or {}
        prior = tunable.declared_migration(d, int(current.get("version") or 0) + 1)
        rec, log_dir = self._new_step(d, "tunable", uses_agent=prior is None)
        proposal, notes = {}, {}
        if prior is None:
            base, ws = self._prepare(d, "tunable", log_dir)
            try:
                wd = ws / "strategies" / code
                try:
                    _, audit_rows = self._copy_safe_sources(d, wd / stt.SOURCE_DIR)
                    rec["ai_source_materials"] = audit_rows
                except FlowError as exc:
                    self._finish_step(d, rec, state="tunable_failed", note=exc.message, last_step="tunable")
                    return None
                shutil.copyfile(d / "規則單.md", wd / "規則單.md")
                self._ws_common_docs(ws)
                sheet = parse(d / "規則單.md")
                fixed = [{"name": p.name, "default": p.default_raw.strip(), "meaning": p.meaning.strip(),
                          "source": p.source_raw.strip()} for p in tunable.fixed_params(sheet)]
                prof = sandbox.tool_profile(ws, with_data=False) if self.cfg.os_sandbox else None
                res = self._call(d, "sheet", "tunable", prompts.task_tunable(code, fixed), base, ws, log_dir, [], prof)
                self._usage(rec, res)
                if res.outcome != "ok":
                    return self._fail_provider(d, rec, res, "tunable")
                block = prompts.parse_result_block(res.result_text) or {}
                if block.get("status") != "done" or not isinstance(block.get("ranges"), dict):
                    why = block.get("reasons") if isinstance(block.get("reasons"), list) else []
                    self._finish_step(d, rec, state="tunable_failed", last_step="tunable",
                                      note="AI 沒有給出允許範圍" + (("：" + "；".join(map(str, why[:5]))) if why else ""))
                    return None
                proposal = block["ranges"]
                notes = block.get("notes") if isinstance(block.get("notes"), dict) else {}
            finally:
                self._cleanup(base)

        def verify_fn(code_dir, start, end, _lint_report):
            from ..stratgen.freeze import read_verify
            self._set_phase(d, "verify")
            try:
                summary = self.tools.verify(code_dir, start, end)
            finally:
                self._set_phase(d, None)
            record = read_verify(code_dir) if summary.get("outcome") == "completed" else None
            return record if isinstance(record, dict) else {"passed": False, "checks": summary.get("checks") or []}

        def record_fn(info):
            stt.update(d, tunable_migration=info)

        verify_range = (current.get("data_range") or {})
        s0, e0 = str(verify_range.get("start") or self.cfg.verify_start), str(verify_range.get("end") or self.cfg.verify_end)

        def implement_fn(code_dir, ranges):
            # 舊實現多半拒收預設值以外的值、邏輯直接讀 DEFAULTS：由寫實現的代理只改參數處理。
            impl_log = log_dir / "impl"
            impl_log.mkdir(parents=True, exist_ok=True)
            base2, ws2 = self._prepare(d, "tunable-impl", impl_log)
            try:
                wd2 = ws2 / "strategies" / code
                shutil.copyfile(d / "規則單.md", wd2 / "規則單.md")
                shutil.copyfile(d / "strategy.py", wd2 / "strategy.py")
                self._ws_common_docs(ws2)
                for rel in ("src/fx/backtest/strategy.py", "src/fx/indicators.py", "src/fx/strategies/ma_cross.py"):
                    (ws2 / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / rel, ws2 / rel)
                st2 = stt.read(d) or {}
                cot_binding = ((st2.get("source_capture") or {}).get("cot_binding")
                               or (st2.get("origin") or {}).get("cot_binding"))
                if cot_binding is not None:
                    # 與寫實現一致：工作目錄裡的 lint / verify 要認得 COT 契約。
                    (wd2 / "COT_REQUIREMENTS.json").write_text(
                        json.dumps(cot_binding, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    capture = st2.get("source_capture") if isinstance(st2.get("source_capture"), dict) else None
                    (wd2 / stt.STATE_NAME).write_text(json.dumps(
                        {"source_capture": capture, "origin": {"cot_binding": (st2.get("origin") or {}).get("cot_binding")}},
                        ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
                allow = [f"Edit(strategies/{code}/strategy.py)",
                         f"Bash(python -m fx strategy lint {code})", f"Bash(python -m fx strategy lint {code} --json)",
                         f"Bash(python -m fx strategy verify {code} --start {s0} --end {e0})"]
                prof = sandbox.tool_profile(ws2, with_data=True, data_dir=getattr(self.tools, "data_dir", None)) \
                    if self.cfg.os_sandbox else None
                res = self._call(d, "impl", "tunable", prompts.task_tunable_impl(code, ranges, s0, e0),
                                 base2, ws2, impl_log, allow, prof)
                self._usage(rec, res)
                if res.outcome != "ok":
                    raise _ProviderFailed(res)
                block = prompts.parse_result_block(res.result_text) or {}
                changed = (wd2 / "strategy.py").is_file() and \
                    (wd2 / "strategy.py").read_bytes() != (d / "strategy.py").read_bytes()
                if block.get("status") == "blocked" and not changed:
                    issues = [str(x)[:300] for x in (block.get("issues") or []) if str(x).strip()][:5]
                    raise tunable.TunableRefused("寫實現的代理無法只改參數處理：" + "；".join(issues or ["沒有列出原因"]))
                # 代理已交回改過的 strategy.py 卻報 blocked（常見於「校驗待平台執行」）：照樣交平台核對，
                # 預設值不變、lint、原區間校驗與成交逐筆相同才算數。
                if not _safe_copy_text(wd2 / "strategy.py", d / "strategy.py", generated_impl=True):
                    raise tunable.TunableRefused("寫實現的代理沒有交回 strategy.py")
            finally:
                self._cleanup(base2)

        try:
            summary = tunable.convert(d, proposal, notes=notes, verify_fn=verify_fn, record_fn=record_fn,
                                      freeze_fn=lambda code_dir: self._freeze_record(code_dir),
                                      implement_fn=implement_fn,
                                      progress=lambda line: self._proc_progress(code, str(line)))
        except _ProviderFailed as exc:
            return self._fail_provider(d, rec, exc.res, "tunable")
        except tunable.TunableRefused as exc:
            self._finish_step(d, rec, state="tunable_failed", note=str(exc)[:2000], last_step="tunable")
            return None
        except Exception as exc:                                     # noqa: BLE001 - 原版已還原，記為出錯可重試
            self._finish_step(d, rec, state="tunable_failed", note=f"轉調參出錯（原版已還原）：{exc}"[:2000],
                              last_step="tunable")
            return None
        note = (f"已轉成可調參數 v{summary['to_version']}（{'、'.join(f'{k} {v}' for k, v in summary['ranges'].items())}），"
                "預設值下成交與原版逐筆相同；接著自動登記調參")
        self._finish_step(d, rec, state="frozen", note=note, last_step=None, tunable_converted=summary,
                          tunable_blocked=None, auto_retries=0)
        return None

    @staticmethod
    def _freeze_record(code_dir: Path) -> dict:
        from ..stratgen.freeze import freeze
        return freeze(Path(code_dir))

    def _confirmed_freeze(self, d: Path, st: dict) -> dict | None:
        """只認已通過校驗、抽查且與當前檔案一致的原版，不以失敗訊息判斷。"""
        from ..stratgen.freeze import FREEZE_NAME, VERIFY_NAME, changed_deps, effective_deps, read_freeze, read_verify
        from ..stratgen.lint import lint

        if (not (d / FREEZE_NAME).is_file() or st.get("code") != d.name or st.get("recovery_hold")
                or st.get("repair_pending_verify") or st.get("repair_pending_impl")
                or not self._review_freeze_eligible(st)):
            return None
        try:
            if any((d / name).is_symlink() for name in (FREEZE_NAME, VERIFY_NAME, "規則單.md", "strategy.py")):
                return None
            doc = read_freeze(d)
            current = doc.get("current") if isinstance(doc, dict) else None
            if not isinstance(current, dict) or doc.get("code") != d.name or doc.get("corrupt"):
                return None
            version = current.get("version")
            verify = read_verify(d) or {}
            if (type(version) is not int or version < 1 or verify.get("version") != version
                    or verify.get("code") != d.name
                    or verify.get("passed") is not True or (st.get("verify") or {}).get("passed") is not True
                    or self._verification_sizing_issue(d, st) or changed_deps(effective_deps(current))):
                return None
            history = doc.get("history")
            if (not isinstance(history, list) or not history or not isinstance(history[-1], dict)
                    or any(history[-1].get(key) != current.get(key)
                           for key in ("version", "code_sha256", "sheet_sha256", "trades_sha256"))):
                return None
            report = lint(d)
            if (not report.ok or report.open_questions or not report.has_code or report.version != version
                    or (report.freeze or {}).get("status") != "frozen"
                    or verify.get("code_sha256") != report.code_sha256
                    or verify.get("sheet_sha256") != report.sheet_sha256):
                return None
            return current
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            # 缺失或損壞的證據不能自動補成成功，保留原本的校驗與拒絕流程。
            return None

    @staticmethod
    def _retained_version(st, current):
        fields = {"state": "frozen", "state_note": f"已凍結 v{current['version']}，沿用原版本。",
                  "last_step": None, "auto_next_at": None, "resume_state": None, "resume_note": None}
        # 轉調參未通過後可能先重做校驗和抽查。保留這一版的停用紀錄，避免掃描器再發起同一轉換。
        frozen_at = _parse_time(current.get("frozen_at"))
        attempt = next((s for s in reversed(st.get("steps") or [])
                        if isinstance(s, dict) and s.get("step") == "tunable"), None)
        started = _parse_time(attempt.get("started")) if attempt else None
        if frozen_at and started and started >= frozen_at and attempt.get("finished"):
            fields["tunable_blocked"] = {"version": current["version"], "code_sha256": current["code_sha256"],
                                         "reason": attempt.get("message"), "at": attempt["finished"]}
            fields["state_note"] += "轉調參未通過，保留原有參數。"
        return fields

    def _finish_existing_freeze(self, d, rec, st, **extra):
        current = self._confirmed_freeze(d, st)
        if not current:
            return False
        fields = self._retained_version(st, current)
        note = fields.pop("state_note")
        self._finish_step(d, rec, note=note, **fields, **extra)
        return True

    def _step_freeze(self, d: Path):
        st = stt.read(d) or {}
        if issue := self._verification_sizing_issue(d, st):
            rec, _ = self._new_step(d, "freeze", uses_agent=False)
            self._wait_for_sizing_verification(d, rec, issue)
            return None
        if not self._review_freeze_eligible(st):
            rec, _ = self._new_step(d, "freeze", uses_agent=False)
            self._finish_step(d, rec, state="review_failed",
                              note=stt.review_freeze_issue(st) or "抽查未全部核實為符合，不能凍結",
                              last_step="review")
            return None
        rec, _ = self._new_step(d, "freeze")
        if self._finish_existing_freeze(d, rec, st):
            return None
        try:
            r = self.tools.freeze(d)
        except Exception as e:                                      # noqa: BLE001
            if self._finish_existing_freeze(d, rec, st):
                return None
            self._finish_step(d, rec, state="freezable", note=str(e), last_step="freeze")
            return None
        self._finish_step(d, rec, state="frozen", note=f"已凍結 v{r.get('version')}", last_step=None)
        return None


AI_FILL_MARK = "<!-- 批量授權 AI 補完 -->"


AI_FILL_SOURCE_HEAD = {
    "impl": "寫實現受阻時停下來報告的問題：",
    "review": "抽查發現規則含糊、成交算不出來的條款（抽查的建議補完僅供參考，須符合原文本意與引擎統一行為）：",
    "mismatch": "抽查判為不符合規則單的成交（重寫實現後仍不符，可能源於規則含糊；按原文本意把相關規則寫清楚，不要遷就現有實現）：",
    "questions": "規則單仍未補完的未決問題：",
}


def prompts_ai_fill_doc(n: int, issues: list[str] | None = None, source: str = "impl") -> str:
    """AI 補完模式的「裁定文件」：不是用戶逐題的答案，而是記下批量授權本身（寫進來源，只增不改）。

    source：問題來自哪一關（impl 寫實現受阻、review 抽查規則含糊、mismatch 抽查不符、questions 未決問題）。
    """
    today = _today()
    L = [f"# 批量授權 AI 補完（{today}）", "", AI_FILL_MARK, "",
         f"用戶已在收件庫批量轉換時授權由 AI 自行補完含糊處，未逐題裁定（{today}）。",
         f"規則單裡還有 {n} 處沒補完：按 `docs/策略生成/系統prompt.md` 第一部分「批量授權模式」逐一補完，標〔AI補完〕。", ""]
    if issues:
        L += [AI_FILL_SOURCE_HEAD.get(source, AI_FILL_SOURCE_HEAD["impl"]), ""] + [f"- {x}" for x in issues] + [""]
    L.append("這份文件由平台自動生成，不是用戶的原話。")
    return "\n".join(L) + "\n"


def _count(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 10 ** 6                   # 壞值當作已用完，寧可淘汰也不無限重跑


def _parse_time(value):
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _review_verdict(t: dict) -> dict:
    """抽查結論的一筆。「算不出來」帶 cause：規則含糊（須有 clause＋suggestion）或證據不足；
    舊格式沒有 cause、或規則含糊卻缺條款／建議的，一律當證據不足（不讓結果無效，也不拿空條款去補規則）。"""
    v = {"trade": str(t.get("trade", ""))[:40], "verdict": str(t.get("verdict", ""))[:10],
         "reason": str(t.get("reason", ""))[:1000]}
    if v["verdict"] != "算不出來":
        return v
    clause = str(t.get("clause") or "").strip()[:500]
    suggestion = str(t.get("suggestion") or "").strip()[:1000]
    if str(t.get("cause") or "").strip() == "規則含糊" and clause and suggestion:
        v.update(cause="規則含糊", clause=clause, suggestion=suggestion)
    else:
        v["cause"] = "證據不足"
        missing = str(t.get("missing") or "").strip()[:500]
        if missing:
            v["missing"] = missing
    return v


def _review_unclear_issues(unclear: list[dict]) -> list[str]:
    """同一條款合併成一項：「規則 X：原句；抽查建議補完：…（成交 #N、#M）」。最多 30 項。"""
    grouped: dict[tuple[str, str], list[str]] = {}
    for v in unclear:
        grouped.setdefault((v["clause"], v["suggestion"]), []).append(v["trade"])
    return [f"規則 {clause}；抽查建議補完：{suggestion}（成交 {'、'.join('#' + t for t in trades)}）"
            for (clause, suggestion), trades in grouped.items()][:30]


def _verify_rerun_note(who: str, ver: dict, bad: list[str], tool_note: str) -> str:
    """給下一次寫實現的說明。逾時：開頭是停在哪個階段和各階段耗時（不被截掉），再提醒速度要求。"""
    if ver.get("outcome") == "timeout":
        stages = ver.get("stage_timings") or {}
        done = stages.get("completed") or {}
        timing = "；".join(f"{k} {v:.1f} 秒" for k, v in done.items()) or "沒有讀到"
        head = (f"{who}校驗逾時（校驗上限不變）。各階段耗時：{timing}"
                + (f"；逾時時停在 {stages['running']}" if stages.get("running") else "")
                + (f"（已進行約 {stages['running_seconds']:.0f} 秒）" if stages.get("running_seconds") is not None else "")
                + "。\n請按系統 prompt「寫實現」裡的執行速度要求改寫（增量狀態、NumPy、不每根重算整個窗口），"
                  "不要改規則或參數。\n")
        return (head + tool_note)[:6000]
    return (f"{who}校驗沒有通過：\n" + "\n".join(f"- {x}" for x in (bad or [tool_note])))[:6000]


def _is_ai_fill_file(p: Path) -> bool:
    try:
        return AI_FILL_MARK in p.read_text(encoding="utf-8")[:2000]
    except OSError:
        return False


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _tail(p: Path, n: int, max_bytes: int = 64_000) -> str:
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(data.splitlines()[-n:])


def _tail_many(paths, n: int, max_bytes: int = 64_000) -> str:
    """Combine a bounded tail from each call log so multi-call steps stay inspectable."""
    paths = list(dict.fromkeys(Path(p) for p in paths))
    if not paths:
        return ""
    per_lines = max(1, n // len(paths))
    per_bytes = max(1024, max_bytes // len(paths))
    chunks = [_tail(path, per_lines, per_bytes) for path in paths]
    text = "\n".join(x for x in chunks if x)
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        text = encoded[-max_bytes:].decode("utf-8", "replace")
    return "\n".join(text.splitlines()[-n:])


def superseded() -> dict:
    """config/superseded.yaml：已被新代號取代的策略（控制台計劃 P1-4）。讀不到就當沒有。"""
    try:
        import yaml
        from ..data import config as data_config
        data = yaml.safe_load((data_config.ROOT / "config" / "superseded.yaml").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}
