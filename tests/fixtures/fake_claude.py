"""假的 `claude` 可執行文件：測試策略生成流程用，不聯網、不調模型。

測試在臨時目錄生成一個可執行包裝腳本，調用 main(scenario_path)。scenario.json：
  {"files": {名字: 文本}, "plan": {"sheet": [動作…], "ruling": […], "impl": […], "review": […]}, "log": calls.jsonl}
每個角色第 k 次被調用時取 plan[角色][k]（超出取最後一個）。動作是字典：
  {"write": {相對工作目錄的路徑: files 裡的名字}, "result": "最後回覆", "rc": 0, "is_error": false,
   "sleep": 秒, "stderr": "…", "spam": 字節數,
   "read": false（不讀任何材料）, "read_file": 來源/下的文件名, "read_path": 相對策略目錄的路徑（如 "規則單.md"）,
   "read_error": true（讀取失敗）}
把收到的參數、工作目錄、環境變量名與部分值記進 log，供測試逐項斷言。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path


def _arg(argv, flag):
    if flag in argv:
        i = argv.index(flag)
        return argv[i + 1] if i + 1 < len(argv) else None
    return None


def role_of(argv) -> str:
    sp = _arg(argv, "--append-system-prompt") or _arg(argv, "--system-prompt") or ""
    task = argv[argv.index("-p") + 1] if "-p" in argv else ""
    if sp.startswith("## 一、寫規則單"):
        return "ruling" if "併入規則單" in task else "sheet"
    if sp.startswith("## 二、寫實現"):
        return "impl"
    if sp.startswith("## 三、抽查"):
        return "review"
    return "unknown"


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(scenario_path: str) -> int:
    argv = sys.argv[1:]
    sc = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    role = role_of(argv)
    log = Path(sc["log"])
    n = 0
    if log.exists():
        n = sum(1 for line in log.read_text(encoding="utf-8").splitlines() if json.loads(line)["role"] == role)
    plan = sc["plan"].get(role) or [{}]
    act = plan[min(n, len(plan) - 1)]
    settings = None
    sp = _arg(argv, "--settings")
    if sp and Path(sp).is_file():
        settings = json.loads(Path(sp).read_text(encoding="utf-8"))
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"role": role, "argv": argv, "cwd": os.getcwd(), "env": dict(os.environ),
                            "settings": settings, "stdin_isatty": sys.stdin.isatty(),
                            "files": sorted(str(p.relative_to(os.getcwd())) for p in Path(os.getcwd()).rglob("*") if p.is_file())},
                           ensure_ascii=False) + "\n")
    emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": ["Bash", "Read", "Edit", "Write"],
          "mcp_servers": [], "model": _arg(argv, "--model"), "permissionMode": _arg(argv, "--permission-mode")})
    task = argv[argv.index("-p") + 1] if "-p" in argv else ""
    m = re.search(r"策略代號 ([a-z][a-z0-9_]*)", task)
    code = m.group(1) if m else "unknown"
    m = re.search(r"抽查報告-\d{8}-\d{6}\.md", task)
    report = m.group(0) if m else "抽查報告.md"
    if role in ("sheet", "ruling") and act.get("read", True):
        source = (Path("strategies") / code / act["read_path"] if act.get("read_path")
                  else Path("strategies") / code / "來源" / act.get("read_file", "01-原始說明.md"))
        emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read",
             "id": "source-read", "input": {"file_path": str(source.resolve())}}]}})
        emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "source-read",
             "is_error": not source.is_file() or act.get("read_error", False), "content": "fixture read"}]}})
    for rel, name in (act.get("write") or {}).items():
        p = Path(os.getcwd()) / rel.replace("__CODE__", code).replace("__REPORT__", report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(sc["files"][name].replace("__CODE__", code), encoding="utf-8")
        emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Write",
                                                             "input": {"file_path": str(p)}}]}})
        emit({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}})
    if act.get("bash"):
        emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                             "input": {"command": act["bash"]}}]}})
        emit({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
                                                       "content": "Permission to use Bash has been denied."}]}})
    if act.get("spam"):
        chunk = "x" * 1000
        for _ in range(int(act["spam"]) // 1000 + 1):
            emit({"type": "assistant", "message": {"content": [{"type": "text", "text": chunk}]}})
    if act.get("sleep"):
        time.sleep(float(act["sleep"]))
    if act.get("stderr"):
        sys.stderr.write(act["stderr"] + "\n")
    rc = int(act.get("rc", 0))
    if act.get("no_result"):
        return rc
    emit({"type": "result", "subtype": "success" if not act.get("is_error") else "error_during_execution",
          "is_error": bool(act.get("is_error")), "result": act.get("result", "完成。").replace("__CODE__", code), "duration_ms": 1234,
          "num_turns": 3, "total_cost_usd": 0.01, "usage": {"input_tokens": 10, "output_tokens": 20},
          "permission_denials": [{"tool_name": "Bash"}] if act.get("bash") else []})
    return rc
