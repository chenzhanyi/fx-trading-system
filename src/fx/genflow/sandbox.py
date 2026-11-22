"""給代理運行的 python 套一層操作系統沙盒（macOS sandbox-exec / Seatbelt）。

Claude Code 的權限清單只約束它自己的工具；被放行的 `python -m fx strategy verify` 會執行代理寫的 strategy.py，
抽查角色的計算腳本更是任意 Python。這些進程讀寫什麼文件、能不能聯網，權限清單管不到，所以：

- 代理的 PATH 裡只有一個目錄（每步單獨生成），其中 `python` 是包裝腳本：
  `exec /usr/bin/sandbox-exec -f <規則> <venv 的 python> -P "$@"`；代理被放行的命令只能經它運行 python。
- 規則一律：禁止聯網；只准寫工作目錄（與 /dev 下幾個設備）；/Users、/Volumes、臨時目錄整體禁讀，
  只開這一步需要的路徑（倉庫的 src、config、venv，寫實現那步另開 data/）。
- 抽查的計算腳本更嚴：只讀得到 numpy 和工作目錄，連 fx 都 import 不了，只准執行 python 本身。
- 後端自己跑 verify / sample 時也套同一種規則（寫入只准這個策略的目錄）。

sandbox-exec 在 macOS 上已標為過時但仍可用；不在 macOS 或找不到它時，genflow 拒絕運行（不降級為不設防）。
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

from ..data.config import ROOT

SANDBOX_EXEC = "/usr/bin/sandbox-exec"


class SandboxUnavailable(Exception):
    pass


def available() -> bool:
    return sys.platform == "darwin" and Path(SANDBOX_EXEC).is_file()


def _q(p) -> str:
    s = str(p)
    if '"' in s or "\\" in s:
        raise ValueError(f"路徑裡有不能放進沙盒規則的字符：{s!r}")
    return f'"{s}"'


def _ancestors(p: Path) -> list[Path]:
    out = []
    p = Path(p)
    while True:
        out.append(p)
        if p.parent == p:
            break
        p = p.parent
    return out


def python_paths() -> dict:
    """當前 python（應是倉庫 venv 的）各處路徑。"""
    exe = Path(sys.executable)
    real = Path(os.path.realpath(exe))
    prefix = Path(sys.prefix)
    out = {"exe": exe, "real": real, "prefix": prefix, "base_prefix": Path(sys.base_prefix)}
    chain, p = [exe], exe
    for _ in range(10):                             # venv/bin/python → python3.14 → /opt/homebrew/... 的符號鏈
        if not p.is_symlink():
            break
        t = Path(os.readlink(p))
        p = Path(os.path.normpath(t if t.is_absolute() else (p.parent / t)))
        chain.append(p)
    out["chain"] = chain
    try:
        import numpy
        out["numpy"] = Path(numpy.__file__).resolve().parent
        out["site"] = out["numpy"].parent
    except ImportError:                              # pragma: no cover - 倉庫依賴裡有 pandas，就有 numpy
        out["numpy"] = out["site"] = None
    return out


def _real(p: Path) -> Path:
    return Path(os.path.realpath(p))


def profile(*, write: list, read: list, read_literal: list = (), strict_exec: bool = False,
            deny_read_roots: list | None = None) -> str:
    """生成 Seatbelt 規則。後寫的規則優先，所以先整體禁、再按需開。"""
    pp = python_paths()
    home = Path.home()
    roots = deny_read_roots if deny_read_roots is not None else ["/Users", "/Volumes", "/private/tmp", "/private/var/folders"]
    if home.as_posix() not in roots and not any(str(home).startswith(r + "/") for r in roots):
        roots = [*roots, str(home)]
    lines = ["(version 1)", "(allow default)", "(deny network*)",
             "(deny file-write*)",
             "(allow file-write* " + " ".join(f"(subpath {_q(x)})" for p in write for x in sorted({Path(p), _real(p)}))
             + ' (literal "/dev/null") (literal "/dev/stdout") (literal "/dev/stderr") (literal "/dev/tty")'
             + ' (literal "/dev/dtracehelper"))',
             "(deny file-read* " + " ".join(f"(subpath {_q(r)})" for r in roots) + ")"]
    lit = set()
    subs = []
    for p in read:
        p = Path(p)
        for x in {p, _real(p)}:
            subs.append(x)
            lit.update(_ancestors(x.parent))
    for p in list(read_literal) + list(pp["chain"]) + [pp["prefix"] / "pyvenv.cfg"]:
        lit.update(_ancestors(Path(p)))
        lit.add(Path(p))
    if subs:
        lines.append("(allow file-read* " + " ".join(f"(subpath {_q(s)})" for s in sorted(set(subs))) + ")")
    lines.append("(allow file-read* " + " ".join(f"(literal {_q(s)})" for s in sorted(lit)) + ")")
    if strict_exec:
        ex = {pp["real"], *(_real(c) for c in pp["chain"])}
        fw = pp["base_prefix"]
        lines.append("(deny process-exec)")
        lines.append("(allow process-exec " + " ".join(f"(literal {_q(e)})" for e in sorted(ex))
                     + f" (subpath {_q(_real(fw))}))")
    return "\n".join(lines) + "\n"


def tool_profile(work: Path, *, with_data: bool, data_dir: Path | None = None, extra_read=()) -> str:
    """lint / verify / sample：讀倉庫代碼與配置（verify、sample 另讀 data/），只寫工作目錄。"""
    pp = python_paths()
    read = [ROOT / "src", ROOT / "config", pp["prefix"], Path(work), *extra_read]
    if with_data:
        read.append(Path(data_dir) if data_dir else ROOT / "data")
        # COT 快取可由 FX_COT_DATA_DIR / settings 指到 data 之外；已核准 COT 契約的策略在 verify 時要讀它（只讀）
        from ..data import config
        read.append(config.cot_data_dir())
    return profile(write=[Path(work)], read=read)


def calc_profile(work: Path) -> str:
    """抽查的計算腳本：只讀 numpy 與工作目錄，只寫 calc/，只准執行 python 本身。"""
    pp = python_paths()
    site = pp["site"]
    read = [Path(work)]
    lit = []
    if pp["numpy"] is not None:
        read.append(pp["numpy"])
        libs = site / "numpy.libs"
        if libs.exists():
            read.append(libs)
        lit.append(site)
    return profile(write=[Path(work) / "calc"], read=read, read_literal=lit, strict_exec=True)


def write_shim(bin_dir: Path, profile_text: str, *, isolated: bool = False, node: str | None = None) -> Path:
    """在 bin_dir 寫 python 包裝腳本（與規則文件）；node 給 claude 自己用（它的啟動腳本是 `#!/usr/bin/env node`）。"""
    if not available():
        raise SandboxUnavailable("找不到 macOS 的 sandbox-exec，無法給代理運行的 python 加沙盒；為安全起見不運行")
    bin_dir = Path(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    prof = bin_dir.parent / (bin_dir.name + ".sb")
    prof.write_text(profile_text, encoding="utf-8")
    flag = "-I" if isolated else "-P"
    py = python_paths()["exe"]
    shim = bin_dir / "python"
    shim.write_text(f'#!/bin/sh\nexec {SANDBOX_EXEC} -f "{prof}" "{py}" {flag} "$@"\n', encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if node:
        link = bin_dir / "node"
        if not link.exists():
            os.symlink(node, link)
    return shim


def sandboxed_argv(profile_path: Path, argv: list[str]) -> list[str]:
    """後端自己運行的命令套沙盒。"""
    if not available():
        raise SandboxUnavailable("找不到 macOS 的 sandbox-exec，無法給校驗加沙盒；為安全起見不運行")
    return [SANDBOX_EXEC, "-f", str(profile_path), *argv]


def find_node() -> str | None:
    return shutil.which("node") or next((p for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node") if Path(p).exists()), None)
