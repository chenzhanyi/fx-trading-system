"""Windows 面板的安裝版本與使用中的舊桌面視窗分開核對。"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import deploy_windows_client as dwc


@pytest.fixture
def stations(monkeypatch):
    hosts = {name: SimpleNamespace(id=name, enabled=True, powershell_worker_root="'C:\\worker'")
             for name in ("home", "office")}
    hashes = {rel: dwc._sha256(dwc.ROOT / src) for src, rel in dwc.PANEL_SOURCES}
    hashes.update({"FxExec.exe": "1" * 64, "FxWorker.exe": "2" * 64})
    reports = {name: {"hashes": hashes.copy(), "integrated": True, "shortcut": True, "desktop": ["FxExec"]}
               for name in hosts}

    def read(host, script):
        assert "Get-FileHash" in script and "外匯工作站.lnk" in script
        assert all(name in script for name in hashes)
        for operation in (".Save(", "Start-Process", "Stop-Process", "Set-Acl", "Remove-Item"):
            assert operation not in script
        if reports[host.id] is None:
            raise RuntimeError("offline")
        return json.dumps(reports[host.id])

    monkeypatch.setattr(dwc.config, "settings", lambda: {})
    monkeypatch.setattr(dwc, "load_hosts", lambda settings: hosts)
    monkeypatch.setattr(dwc, "_remote_result", read)
    return reports


def test_check_ui_reports_installation_and_desktop_separately(stations, capsys):
    stations["office"]["desktop"].append("FxWorker")
    assert dwc.main(["check-ui", "home", "office"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["same_installation"]
    assert result["hosts"]["office"]["desktop"] == ["FxExec", "FxWorker"]
    assert result["hosts"]["home"]["desktop"] == ["FxExec"]


@pytest.mark.parametrize("change", ["FxExec.exe", "FxWorker.exe", "ResearchClient.cs", "missing",
                                    "offline", "unverified", "shortcut", "integrated"])
def test_check_ui_rejects_drift_and_missing_evidence(stations, change, capsys):
    office = stations["office"]
    if change == "offline":
        stations["office"] = None
    elif change == "missing":
        for host in stations.values():
            del host["hashes"]["FxWorker.exe"]
    elif change == "unverified":
        office["hashes"] = None
    elif change in ("shortcut", "integrated"):
        office[change] = False
    else:
        office["hashes"][change] = "0" * 64
    assert dwc.main(["check-ui", "office", "home"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["same_installation"]
    assert set(result["hosts"]) == {"home", "office"}
    if change == "ResearchClient.cs":
        assert result["hosts"]["office"]["source_mismatch"] == [change]


def test_launcher_preserves_start_and_only_creates_missing_integrated_link():
    script = dwc._launcher_script(SimpleNamespace(powershell_worker_root="'C:\\worker'"),
                                  "S-1-5-21-1-2-3-1000", ".fx-launcher-" + "0" * 32)
    assert script.index("Unexpected launcher file contents") < script.index("外匯工作站.lnk")
    assert "FX Integrated Workstation" in script and "config/edge.local.yaml" in script
    assert script.index("if (!(Test-Path -LiteralPath $panelLink))") < script.index("$shortcut.Save()")
    assert "$shortcut.TargetPath -ne $panel" in script and "$shortcut.Arguments" in script
    assert "Start-Process" not in script and "Stop-Process" not in script
