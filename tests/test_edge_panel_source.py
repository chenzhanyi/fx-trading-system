"""EdgeExec 面板原始碼靜態檢查（不需 Windows）。"""
import re
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent / "apps" / "EdgeExec"
SRC = (DIR / "FxExec.cs").read_text(encoding="utf-8")

_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"')


def _code_lines():
    return [(i + 1, l) for i, l in enumerate(SRC.splitlines())]


def _strip_strings(line):
    return _STRING.sub('""', line)


def test_no_csharp6_syntax():
    bad = []
    for no, line in _code_lines():
        code = _strip_strings(line).split("//")[0]
        if '$"' in line:
            bad.append((no, "interpolated string"))
        if re.search(r"\?\.|\?\[", code):
            bad.append((no, "null-conditional"))
        if "nameof(" in code:
            bad.append((no, "nameof"))
        if "=>" in code:
            bad.append((no, "=> (lambda/expression-bodied)"))
        if "out var " in code or "is not " in code:
            bad.append((no, "C# 7+ feature"))
    assert not bad, bad


def test_ui_strings_have_no_mechanism_words():
    banned = ["/edge/v1", "schema", "seq", "outbox", "json", "acked", "http"]
    bad = []
    for no, line in _code_lines():
        if "DefaultStatusUrl =" in line or "J." in line or "--status-url" in line:
            continue  # 狀態網址常數、JSON 取值鍵、命令列參數
        if "RegisterWindowMessage" in line or "Mutex(" in line:
            continue
        for m in _STRING.finditer(line):
            text = m.group(1).lower()
            if any(w in text for w in banned):
                bad.append((no, m.group(1)))
    assert not bad, bad


def test_build_script_files_exist():
    build = (DIR / "build.ps1").read_text(encoding="utf-8")
    names = re.findall(r"Join-Path \$PSScriptRoot '([^']+)'", build)
    assert "FxExec.cs" in names and "FxExec.manifest" in names
    for n in names:
        assert (DIR / n).is_file(), n
    assert "FxWorker" not in build
    assert "/langversion:5" in build


def test_installer_is_unprivileged_and_minimal():
    ps1 = (DIR / "Install-Edge.ps1").read_text(encoding="utf-8")
    for banned in ["-RunLevel Highest", "netsh", "New-NetFirewallRule", "Stop-Process", "terminal.exe"]:
        assert banned not in ps1, banned
    assert "-RunLevel Limited" in ps1
    assert "FX Edge Executor" in ps1
    cmd = (DIR / "Install-Edge.cmd").read_text(encoding="utf-8")
    assert "-ExecutionPolicy Bypass" in cmd and "Install-Edge.ps1" in cmd


def test_watchdog_contract_strings():
    assert '"hold"' in SRC and '"stop-request"' in SRC
    assert "fx edge run" in SRC
    assert "FX_EDGE_CONFIG" in SRC and "edge.local.yaml" in SRC
    assert "--root" in SRC


def test_status_url_constant_present_once():
    assert SRC.count("/edge/v1/status") == 1
    assert "8795" in SRC


def test_integrated_panel_keeps_old_shortcut_and_read_only_preview():
    worker = (DIR.parent / "WindowsWorker/FxWorker.cs").read_text(encoding="utf-8")
    build = (DIR / "build.ps1").read_text(encoding="utf-8")
    assert "/main:FxExec.Program" in build and "/define:WITH_RESEARCH" in build
    assert "FX Integrated Workstation" in SRC and "FX Integrated Workstation" in worker
    assert "args.Length == 0 && OpenWorkstation()" in worker
    assert "if (preview) return;" in SRC and SRC.index("if (preview) return;") < SRC.index("supervisor.Start();")
    assert "research.StartEmbedded();" in SRC and "research.TopLevel = false" in SRC
    assert "research.Writing" in SRC
    assert "if (!preview) supervisor.Stop(false);" in SRC
    assert "fx.workstation" not in SRC  # 研究指令仍只經既有 WorkerCli。
