"""後端自己做的判定：lint（進程內，只解析不執行）、verify / sample（子進程，套沙盒）、freeze；以及按路徑 git 提交。

判定一律由這裡做，不採信代理自己說的「已通過」。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from ..data.config import ROOT
from . import sandbox

GIT_TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"
_git_lock = threading.Lock()


def lint_summary(code_dir: Path) -> dict:
    from ..stratgen.lint import lint
    rep = lint(Path(code_dir))
    d = rep.as_dict()
    return {"ok": d["ok"], "errors": [f"{e['where']}：{e['message']}" if e["where"] else e["message"] for e in d["errors"]],
            "n_warnings": len(d["warnings"]),
            "warnings": [f"{e['where']}：{e['message']}" if e["where"] else e["message"] for e in d["warnings"]][:50],
            "open_questions": d["open_questions"], "question_levels": d["question_levels"],
            "has_code": d["has_code"], "version": d["version"]}


class ProcTools:
    """默認實現：verify / sample 在子進程裡跑 `python -m fx strategy …`，外面套沙盒（只准寫這個策略的目錄）。"""

    def __init__(self, *, data_dir: Path | None = None, timeout_s: float = 1800, use_sandbox: bool = True):
        self.data_dir = data_dir
        self.timeout_s = timeout_s
        self.use_sandbox = use_sandbox

    def lint(self, code_dir: Path) -> dict:
        return lint_summary(code_dir)

    def _run(self, code_dir: Path, args: list[str]) -> tuple[int, str]:
        code_dir = Path(code_dir).resolve()
        env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "TMPDIR") if os.environ.get(k)}
        env.update({"PATH": "/usr/bin:/bin", "FX_STRATEGIES_DIR": str(code_dir.parent), "PYTHONIOENCODING": "utf-8",
                    "PYTHONDONTWRITEBYTECODE": "1"})
        if self.data_dir:
            env["FX_DATA_DIR"] = str(self.data_dir)
        argv = [sys.executable, "-P", "-m", "fx", "strategy", *args]
        prof = None
        if self.use_sandbox:
            fd, prof = tempfile.mkstemp(suffix=".sb", prefix="fx-verify-")
            os.close(fd)
            Path(prof).write_text(sandbox.tool_profile(code_dir, with_data=True, data_dir=self.data_dir), encoding="utf-8")
            argv = sandbox.sandboxed_argv(Path(prof), argv)
        try:
            p = subprocess.run(argv, cwd=str(code_dir), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=self.timeout_s)
            return p.returncode, (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
        except subprocess.TimeoutExpired:
            return -1, "校驗超過時限"
        finally:
            if prof:
                Path(prof).unlink(missing_ok=True)

    def verify(self, code_dir: Path, start: str, end: str) -> dict:
        rc, out = self._run(code_dir, ["verify", Path(code_dir).name, "--start", start, "--end", end])
        rec = None
        f = Path(code_dir) / "校驗記錄.json"
        if f.is_file():
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                rec = None
        fresh = rec is not None and rc in (0, 1) and "已寫" in out
        tail = "\n".join(out.strip().splitlines()[-25:])
        if not fresh:
            return {"passed": False, "n_trades": None, "zero_trades": False, "text": tail or f"校驗沒有運行（返回碼 {rc}）",
                    "checks": []}
        return {"passed": bool(rec.get("passed")), "n_trades": rec.get("n_trades"),
                "zero_trades": bool(rec.get("zero_trades_need_review")), "text": tail,
                "checks": [{"name": c.get("name"), "passed": c.get("passed"), "detail": c.get("detail")} for c in rec.get("checks") or []],
                "range": [start, end]}

    def sample(self, code_dir: Path, n: int, start: str, end: str) -> Path:
        rc, out = self._run(code_dir, ["sample", Path(code_dir).name, "--n", str(n), "--start", start, "--end", end])
        m = re.search(r"已寫 (\S+\.md)", out)
        if rc != 0 or not m:
            raise RuntimeError("抽樣沒有成功：" + "\n".join(out.strip().splitlines()[-10:]))
        p = Path(m.group(1))
        if not p.is_absolute():
            p = Path(code_dir) / p
        return p

    def freeze(self, code_dir: Path) -> dict:
        from ..stratgen.freeze import FreezeRefused, freeze
        try:
            rec = freeze(Path(code_dir))
        except FreezeRefused as e:
            raise RuntimeError("不能凍結：" + "；".join(map(str, e.args[0]))) from None
        return {"version": rec.get("version"), "date": rec.get("date")}


def git_commit(code_dir: Path, message: str) -> str:
    """`git add strategies/<代號>` 後只提交這個路徑（不 push）。不在 git 倉庫裡 ⟹ 跳過。返回說明。"""
    code_dir = Path(code_dir).resolve()
    with _git_lock:
        try:
            top = subprocess.run(["git", "-C", str(code_dir), "rev-parse", "--show-toplevel"], capture_output=True,
                                 text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return "沒有提交（找不到 git）"
        if top.returncode != 0:
            return "沒有提交（不在 git 倉庫裡）"
        root = Path(top.stdout.strip()).resolve()
        rel = str(code_dir.relative_to(root))
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        r = subprocess.run(["git", "-C", str(root), "add", "--", rel], capture_output=True, text=True, env=env, timeout=60)
        if r.returncode != 0:
            return "沒有提交（git add 失敗：" + r.stderr.strip()[-200:] + "）"
        diff = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--quiet", "--", rel], env=env, timeout=60)
        if diff.returncode == 0:
            return "沒有改動，未提交"
        msg = message.rstrip() + "\n\n" + GIT_TRAILER + "\n"
        r = subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", msg, "--", rel],
                           capture_output=True, text=True, env=env, timeout=120)
        if r.returncode != 0:
            return "提交失敗：" + (r.stderr or r.stdout).strip()[-300:]
        h = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
        return "已提交 " + h.stdout.strip()
