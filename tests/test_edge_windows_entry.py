"""工作站獨立入口 python -m fx.edge 不得依賴 POSIX 專屬模組（Windows 沒有 fcntl；12-13 真機踩到）。"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BLOCK = "import sys; sys.modules['fcntl'] = None; sys.modules['termios'] = None; "


def _run(code: str):
    return subprocess.run([sys.executable, "-c", BLOCK + code], cwd=ROOT / "src",
                          capture_output=True, text=True, timeout=120)


def test_edge_entry_imports_without_fcntl():
    r = _run("import runpy; sys.argv=['fx.edge','--help']; runpy.run_module('fx.edge', run_name='__main__')")
    assert "fcntl" not in r.stderr, r.stderr
    assert r.returncode == 0, r.stderr


def test_edge_runner_and_follow_import_without_fcntl():
    r = _run("import fx.edge.runner, fx.edge.follow, fx.edge.outbox, fx.edge.server, fx.edge.cli")
    assert r.returncode == 0, r.stderr


def test_windows_commands_use_standalone_entry():
    for rel in ("src/fx/edge/pull.py", "scripts/deploy_edge.py", "apps/EdgeExec/FxExec.cs"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "-m fx edge" not in text, rel
        assert "-m fx.edge" in text, rel
