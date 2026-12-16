"""調用本機 Claude Code 命令行（無頭模式 `claude -p`）。

每次調用：
- 工作目錄是一個臨時目錄（不在倉庫裡、不在 git 倉庫裡），裡面只有這個角色可以看的文件的副本；
  Claude Code 默認只讀得到工作目錄，工作目錄以外的讀取在 dontAsk 模式下一律被拒（已實測）。
- 權限放在每步單獨生成的設置文件裡（`--settings`），模式 dontAsk：凡是沒有明確放行的操作都直接拒絕，不彈確認。
- `--setting-sources ""` 不加載用戶級、項目級、本地設置（因而不加載用戶的鉤子、插件、權限規則）；
  `--strict-mcp-config` 加空的 `--mcp-config` 不加載任何 MCP；`--tools` 只開 Read/Edit/Write/Bash；
  `--disable-slash-commands` 關掉技能；`--no-session-persistence` 不保存會話。
- 子進程環境變量從零組裝（白名單），不繼承平台進程的環境；PATH 只有本步生成的 bin 目錄（沙盒 python 與 node）和系統目錄。
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import worker_process

ROLE_TOOLS = "Read,Edit,Write,Bash"
DISALLOWED = ["WebFetch", "WebSearch", "Task", "Agent", "NotebookEdit", "Glob", "Grep", "TodoWrite",
              "KillShell", "BashOutput", "SlashCommand", "Skill", "ExitPlanMode", "mcp__*"]
SYS_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
# 額度用盡、限流：結果事件標錯誤、或非零退出時，在結果文字與 stderr 裡找這些說法
QUOTA_RE = re.compile(
    r"usage[ _-]limit|rate[ _-]?limit|overloaded_error|too many requests|insufficient_quota|"
    r"\b(?:http(?:/\d(?:\.\d)?)?|(?:api )?error(?: code)?|status(?: code)?)\s*[:=]?\s*429\b|^\s*429\s*$|"
    r"(?:hit|reached) your (?:(?:plan|daily|weekly|message) )?limit\b|(?:5|five)[ -]hour limit|weekly limit|"
    r"out of (?:extra )?usage|"
    r"(?:exceeded|exhausted) (?:your |the )?(?:current |api |usage )?quota|"
    r"(?<!disk )(?<!storage )\bquota(?: (?:has been|is|was))?[ _-](?:exceeded|exhausted|reached)|"
    r"\bout of (?:api )?quota|^\s*quota\s*$",
    re.I | re.M)


@dataclass
class RoleSpec:
    role: str                       # sheet / impl / review
    allow: list[str]
    deny: list[str]
    system_prompt: str
    task_prompt: str


def permission_settings(spec: RoleSpec) -> dict:
    return {
        "permissions": {"allow": list(spec.allow), "deny": list(spec.deny), "defaultMode": "dontAsk",
                        "disableBypassPermissionsMode": "disable"},
        "disableAllHooks": True,
        "enableAllProjectMcpServers": False,
        "cleanupPeriodDays": 1,
    }


def build_argv(claude_bin: str, spec: RoleSpec, settings_path: Path, *, model: str, effort: str,
               system_prompt_mode: str = "append") -> list[str]:
    sp_flag = "--system-prompt" if system_prompt_mode == "replace" else "--append-system-prompt"
    return [claude_bin, "-p", spec.task_prompt,
            "--output-format", "stream-json", "--verbose",
            "--model", model, "--effort", effort,
            sp_flag, spec.system_prompt,
            "--tools", ROLE_TOOLS,
            "--disallowedTools", *DISALLOWED,
            "--permission-mode", "dontAsk",
            "--settings", str(settings_path),
            "--setting-sources", "",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--disable-slash-commands",
            "--no-session-persistence"]


def role_env(bin_dir: Path, *, strategies_dir: Path, passthrough: list[str] = (), base: dict | None = None) -> dict:
    """白名單環境變量。HOME 留著（Claude Code 從鑰匙串和 ~/.claude.json 取登錄狀態）；其餘憑據類變量一概不帶。"""
    src = os.environ if base is None else base
    env = {k: src[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "TMPDIR") if src.get(k)}
    env.setdefault("LANG", "en_US.UTF-8")
    env.update({"PATH": f"{bin_dir}:{SYS_PATH}", "TERM": "dumb", "NO_COLOR": "1",
                "FX_STRATEGIES_DIR": str(strategies_dir), "PYTHONIOENCODING": "utf-8",
                "PYTHONDONTWRITEBYTECODE": "1", "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_ERROR_REPORTING": "1",
                "DISABLE_TELEMETRY": "1"})
    for k in passthrough:
        if src.get(k) and k not in env:
            env[k] = src[k]
    return env


# ── 運行 ───────────────────────────────────────────────
@dataclass
class RunResult:
    rc: int | None
    outcome: str                    # ok / error / timeout / too_big / cancelled / quota / no_start
    result_text: str = ""
    is_error: bool = False
    usage: dict = field(default_factory=dict)
    cost_usd: float | None = None
    duration_s: float = 0.0
    num_turns: int | None = None
    denials: list = field(default_factory=list)
    message: str = ""
    stderr_tail: str = ""
    material_read: bool | None = None
    read_sources: set[str] = field(default_factory=set)


def _short(s: str, n: int = 120) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _rel(path: str, cwd: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(Path(cwd).resolve()))
    except (ValueError, OSError):
        return path


def progress_lines(ev: dict, cwd: Path) -> list[str]:
    """把一條 stream-json 事件整理成交易者看得懂的進度行（可為空）。"""
    t = ev.get("type")
    out = []
    if t == "system" and ev.get("subtype") == "init":
        out.append(f"開始（模型 {ev.get('model') or '—'}）")
    elif t == "assistant":
        for c in (ev.get("message") or {}).get("content") or []:
            if c.get("type") == "tool_use":
                name, inp = c.get("name"), c.get("input") or {}
                if name == "Read":
                    out.append("讀 " + _rel(inp.get("file_path", ""), cwd))
                elif name in ("Write", "Edit"):
                    out.append(("寫 " if name == "Write" else "改 ") + _rel(inp.get("file_path", ""), cwd))
                elif name == "Bash":
                    out.append("運行 " + _short(inp.get("command", ""), 160))
                else:
                    out.append("使用工具 " + str(name))
            elif c.get("type") == "text" and c.get("text", "").strip():
                out.append("說明：" + _short(c["text"], 160))
    elif t == "user":
        for c in (ev.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("is_error"):
                x = c.get("content")
                x = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
                out.append("　被拒絕或出錯：" + _short(re.sub(r"</?tool_use_error>", "", x), 140))
    elif t == "result":
        status = "出錯" if ev.get("is_error") else "完成"
        if ev.get("duration_ms") is not None:
            secs = ev["duration_ms"] / 1000
            status += f"，{secs:.0f} 秒，{ev.get('num_turns') or 0} 輪"
        out.append(f"結束（{status}）")
    return out


def run(argv: list[str], *, cwd: Path, env: dict, log_dir: Path, timeout_s: float, max_output_bytes: int,
        on_start=None, on_progress=None, cancelled=lambda: False, normalize=None) -> RunResult:
    """運行並逐行讀 stream-json；原始輸出寫 log_dir/raw.jsonl，stderr 寫 stderr.txt，進度行寫 progress.txt。"""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    raw_f = open(log_dir / "raw.jsonl", "wb")
    err_f = open(log_dir / "stderr.txt", "wb")
    prog_f = open(log_dir / "progress.txt", "a", encoding="utf-8")
    t0 = time.monotonic()
    res = RunResult(rc=None, outcome="error")
    try:
        proc = worker_process.launch(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        res.outcome, res.message = "no_start", f"AI 沒能啟動：{e}"
        for f in (raw_f, err_f, prog_f):
            f.close()
        return res
    if on_start:
        on_start(proc)
    state = {"bytes": 0, "killed": None}
    err_buf = bytearray()

    def kill(why):
        if state["killed"] is None:
            state["killed"] = why
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

        def hard():
            time.sleep(5)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        threading.Thread(target=hard, daemon=True).start()

    def read_err():
        for chunk in iter(lambda: proc.stderr.read(4096), b""):
            state["bytes"] += len(chunk)
            err_f.write(chunk)
            err_buf.extend(chunk)
            del err_buf[:-8000]
            if state["bytes"] > max_output_bytes:
                kill("too_big")

    def watchdog():
        while proc.poll() is None:
            if time.monotonic() - t0 > timeout_s:
                kill("timeout")
                return
            if cancelled():
                kill("cancelled")
                return
            time.sleep(0.5)

    te = threading.Thread(target=read_err, daemon=True)
    tw = threading.Thread(target=watchdog, daemon=True)
    te.start()
    tw.start()
    final = None
    for line in iter(proc.stdout.readline, b""):
        state["bytes"] += len(line)
        raw_f.write(line)
        if state["bytes"] > max_output_bytes:
            kill("too_big")
            break
        try:
            ev = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if normalize is not None:
            ev = normalize(ev)
            if ev is None:
                continue
        if ev.get("type") == "result":
            final = ev
        for p in progress_lines(ev, cwd):
            stamp = time.strftime("%H:%M:%S")
            prog_f.write(f"{stamp} {p}\n")
            prog_f.flush()
            if on_progress:
                on_progress(p)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        kill(state["killed"] or "timeout")
        proc.wait()
    te.join(timeout=5)
    for f in (raw_f, err_f, prog_f):
        f.close()
    res.rc = proc.returncode
    res.duration_s = round(time.monotonic() - t0, 1)
    res.stderr_tail = bytes(err_buf).decode("utf-8", "replace")[-2000:]
    if final:
        res.result_text = str(final.get("result") or "")
        res.is_error = bool(final.get("is_error")) or str(final.get("subtype", "")).startswith("error")
        res.usage = final.get("usage") or {}
        res.cost_usd = final.get("total_cost_usd")
        res.num_turns = final.get("num_turns")
        res.denials = final.get("permission_denials") or []
    if state["killed"]:
        res.outcome = state["killed"]
        res.message = {"timeout": f"超過時限（{timeout_s / 60:.0f} 分鐘），已停止",
                       "too_big": "輸出超過上限，已停止", "cancelled": "已取消"}[state["killed"]]
        return res
    blob = res.result_text + "\n" + res.stderr_tail
    if (res.is_error or res.rc != 0 or final is None) and QUOTA_RE.search(blob):
        res.outcome, res.message = "quota", "額度用盡或被限流，可稍後重試：" + _short(res.result_text or res.stderr_tail, 200)
    elif final is None:
        res.outcome, res.message = "error", f"AI 沒有給出結果（返回碼 {res.rc}）：" + _short(res.stderr_tail, 300)
    elif res.is_error or res.rc != 0:
        res.outcome, res.message = "error", "AI 運行出錯：" + _short(res.result_text or res.stderr_tail, 300)
    else:
        res.outcome = "ok"
    return res
