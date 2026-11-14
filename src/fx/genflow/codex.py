"""Codex CLI adapter for the existing role workspaces and generation queue."""
from __future__ import annotations

import json
import os
import re

from .claude import SYS_PATH


def _platform_validation_prompts(role: str, instructions: str, task: str) -> tuple[str, str]:
    """Do not ask Codex roles to run Python when their PATH intentionally has no shim."""
    if role == "sheet":
        instructions = instructions.replace(
            "寫完後運行 `python -m fx strategy lint <代號>`，把報出的問題改掉。",
            "完成規則單後交付；平台收回文件後會執行 lint，請勿在此 Codex 角色中執行 Python 校驗命令。",
        )
        task = re.sub(
            r"(?m)^- 寫完運行（逐字照寫）：`python -m fx strategy lint [^`]+`，把報出的錯誤改到零。$",
            "- 完成後直接交付規則單；平台收回文件後會執行 lint，請勿在此 Codex 角色中執行 Python 校驗命令。",
            task,
        )
    elif role == "impl":
        instructions = re.sub(
            r"(?ms)^寫完後依次運行並報告結果：\n\n```\npython -m fx strategy lint <代號>\npython -m fx strategy verify <代號>\n```",
            "完成 strategy.py 後直接交付；平台收回文件後會執行 lint 和 verify，請勿在此 Codex 角色中執行 Python 校驗命令。",
            instructions,
        )
        task = re.sub(
            r"(?ms)^- 寫完依次運行（逐字照寫）：\n  - `python -m fx strategy lint [^`]+`\n  - `python -m fx strategy verify [^`]+`\n",
            "- 完成 strategy.py 後直接交付；平台收回文件後會執行 lint 和 verify，請勿在此 Codex 角色中執行 Python 校驗命令。\n",
            task,
        )
        task = task.replace(
            '- 寫完並跑過 lint、verify：`"status": "done"`。',
            '- 完成並交付實現：`"status": "done"`；lint、verify 由平台執行。',
        )
    elif role == "review":
        if "__CALC_PREPARE__" in task:
            instructions += "抽查準備階段只允許建立 calc/audit.py。此階段不提供 Python 執行入口，不得讀 strategy.py，不得自報執行結果。"
        elif "__CALC_CONCLUSION__" in task:
            instructions += "抽查結論階段只能讀取平台已執行的完整結果文件及原始規則單/樣本，唯一可寫路徑是任務指定的抽查報告。不得修改計算腳本或stdout/stderr/result，不得聲稱未出現在平台輸出中的計算結果。"
        else:
            task = task.replace(
                "- 需要計算時，可以把 Python 腳本寫在 `calc/` 目錄下，然後運行 `python calc/腳本名.py`（只有標準庫和 numpy；運行環境不能聯網，只讀當前工作目錄提供的材料及標準庫/numpy，只能寫 `calc/`）。\n"
                "  工作目錄提供規則單、成交抽樣、引擎統一行為；若 sample 工具產出同 stem 的 `.json` manifest 和 `.npz` 原始行情附件，也一併提供。不得讀取工作目錄以外的文件。",
                "- 目前沒有可用的 Python 計算入口。可以在 `calc/` 準備核算腳本供平台檢查，但不得聲稱腳本已執行，也不得把未執行腳本的預期輸出當作證據。\n"
                "  能依成交材料和規則單直接核實的項目仍須逐筆核實；需要數值計算但無法獨立核實的項目標為「算不出來」，說明缺少的計算結果。\n"
                "  不得把策略自身快照當成獨立核算證據，也不得改用其他命令或路徑繞過執行限制。",
            )
    return instructions, task


def build_argv(binary: str, *, instructions: str, task: str, writable: list[str],
               model: str | None, effort: str, role: str | None = None) -> list[str]:
    # Model-generated commands can see only the role workspace and system tools.
    # The CLI itself can authenticate and connect to OpenAI.
    if role:
        instructions, task = _platform_validation_prompts(role, instructions, task)
    instructions += "\n\n本次使用 Codex CLI。只能使用當前工作目錄裡提供的材料，其他內容均不可讀。"
    if role in ("sheet", "impl"):
        instructions += "寫規則單與寫實現時，平台會在收回文件後執行 lint、verify，請交付文件並如實說明校驗由平台執行。"
    elif role == "review" and not any(marker in task for marker in ("__CALC_PREPARE__", "__CALC_CONCLUSION__")):
        instructions += (
            "目前此 Codex 抽查角色沒有可用的 Python 計算入口。可在 calc/ 準備核算腳本供平台檢查，但不得聲稱已執行。"
            "能依材料直接核實的逐項核實；需要計算而無法獨立核實的標為算不出來。"
            "策略自身快照不構成獨立核算證據，不得改命令或路徑繞過限制。"
        )
    paths = {".": "read", **dict.fromkeys(writable, "write")}
    entries = ", ".join(f"{json.dumps(path, ensure_ascii=False)}={json.dumps(mode)}" for path, mode in paths.items())
    overrides = [
        'approval_policy="never"',
        'default_permissions="fx-role"',
        'permissions.fx-role.filesystem={":root"="deny", ":minimal"="read", ":workspace_roots"={' + entries + '}}',
        'permissions.fx-role.network.enabled=false',
        'shell_environment_policy.inherit="none"',
        'shell_environment_policy.set.PATH="/usr/bin:/bin:/usr/sbin:/sbin"',
        'web_search="disabled"',
        'features.apps=false',
        'features.hooks=false',
        'features.multi_agent=false',
        'features.shell_snapshot=false',
        'features.memories=false',
        'mcp_servers={}',
        f'developer_instructions={json.dumps(instructions, ensure_ascii=False)}',
        f'model_reasoning_effort={json.dumps(effort)}',
    ]
    argv = [binary, "exec", "--json", "--ephemeral", "--skip-git-repo-check",
            "--ignore-user-config", "--ignore-rules", "--strict-config"]
    for setting in overrides:
        argv.extend(["-c", setting])
    if model:
        argv.extend(["--model", model])
    return [*argv, "--", task]


def role_env() -> dict:
    keys = ("HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "CODEX_HOME", "CODEX_API_KEY")
    env = {key: os.environ[key] for key in keys if os.environ.get(key)}
    # The npm wrapper may need Homebrew's node. The agent shell has its own PATH.
    env.update(PATH=f"/opt/homebrew/bin:/usr/local/bin:{SYS_PATH}", NO_COLOR="1")
    return env


class Events:
    """Translate Codex JSONL into the existing progress and result format."""

    def __init__(self):
        self.message = ""
        self.error = ""

    def __call__(self, event: dict) -> dict | None:
        kind = event.get("type")
        if kind == "thread.started":
            return {"type": "system", "subtype": "init", "model": "Codex CLI"}
        if kind in ("item.started", "item.completed"):
            item = event.get("item") or {}
            item_type = item.get("type")
            if kind == "item.completed" and item_type == "agent_message":
                self.message = item.get("text") or ""
                content = {"type": "text", "text": self.message}
            elif kind == "item.started" and item_type == "command_execution":
                content = {"type": "tool_use", "name": "Bash", "input": {"command": item.get("command") or ""}}
            else:
                return None
            return {"type": "assistant", "message": {"content": [content]}}
        if kind == "turn.completed":
            return {"type": "result", "result": self.message, "usage": event.get("usage")}
        if kind in ("error", "turn.failed"):
            self.error = (event.get("error") or {}).get("message") or event.get("message") or self.error
            return {"type": "result", "result": self.error, "is_error": True}
        return None
