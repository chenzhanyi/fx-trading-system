"""工作站執行器 E1 的部署與控制：A 控制語義（hold/stop-request/埠佔用/無 settings.yaml）＋ B scripts/deploy_edge.py。"""
import base64
import hashlib
import json
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from fx.data import config
from fx.edge import runner as edge_runner
from fx.edge import settings as edge_settings
from fx.edge.runner import run
from fx.edge.settings import EdgeConfig
from fx.shadow.hosts import Host

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import deploy_edge  # noqa: E402

SYMS = {"EURUSD": config.symbol("EURUSD")}
TOKEN = "edge-token-0123456789abcd"


# ── A：控制語義 ──────────────────────────────────────────
def _cfg(tmp_path, **kw):
    return EdgeConfig(root=tmp_path / "ws", mt4_port=0, status_port=0, status_every_s=0.1, periodic_every_s=0.2, **kw)


ST = {"bridge": {"symbol_map": {"EURUSD": "EURUSD"}}}


def _start(ecfg, tmp_path):
    ready, rc = {}, {}
    t = threading.Thread(target=lambda: rc.setdefault("rc", run(
        ecfg, ST, symbols=SYMS, project_root=tmp_path, stop=threading.Event(),
        on_ready=lambda e, s: ready.setdefault("up", True))), daemon=True)
    t.start()
    deadline = time.time() + 10
    while "up" not in ready and "rc" not in rc and time.time() < deadline:
        time.sleep(0.02)
    return t, ready, rc


def test_hold_present_at_start_exits_4(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    ecfg = _cfg(tmp_path)
    ecfg.hold_file.parent.mkdir(parents=True)
    ecfg.hold_file.write_text("hold")
    assert run(ecfg, ST, symbols=SYMS, project_root=tmp_path) == 4
    assert "暫停標記" in capsys.readouterr().err


def test_hold_appearing_while_running_exits_4(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    monkeypatch.setattr(edge_runner, "CONTROL_CHECK_S", 0.2)
    ecfg = _cfg(tmp_path)
    t, ready, rc = _start(ecfg, tmp_path)
    assert ready.get("up")
    ecfg.hold_file.write_text("hold")
    t.join(10)
    assert rc.get("rc") == 4 and not t.is_alive()
    assert ecfg.hold_file.exists()                    # hold 不由執行器刪
    # 鎖已釋放，但 hold 還在 ⟹ 再起仍是 4
    assert run(ecfg, ST, symbols=SYMS, project_root=tmp_path) == 4


def test_stop_request_deleted_and_exit_0(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    monkeypatch.setattr(edge_runner, "CONTROL_CHECK_S", 0.2)
    ecfg = _cfg(tmp_path)
    t, ready, rc = _start(ecfg, tmp_path)
    assert ready.get("up")
    ecfg.stop_file.write_text("x")
    t.join(10)
    assert rc.get("rc") == 0 and not ecfg.stop_file.exists()


def test_stale_stop_request_at_start_is_cleared_not_obeyed(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    monkeypatch.setattr(edge_runner, "CONTROL_CHECK_S", 0.2)
    ecfg = _cfg(tmp_path)
    ecfg.stop_file.parent.mkdir(parents=True)
    ecfg.stop_file.write_text("old")
    t, ready, rc = _start(ecfg, tmp_path)
    time.sleep(0.8)
    assert ready.get("up") and t.is_alive() and not ecfg.stop_file.exists()
    ecfg.stop_file.write_text("x")
    t.join(10)
    assert rc.get("rc") == 0


def test_port_in_use_exits_5_with_chinese_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if hasattr(socket, "SO_EXCLUSIVEADDRUSE") else socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        ecfg = _cfg(tmp_path)
        ecfg.mt4_port = s.getsockname()[1]
        assert run(ecfg, ST, symbols=SYMS, project_root=tmp_path) == 5
    finally:
        s.close()
    err = capsys.readouterr().err
    assert "被其他程式佔用" in err
    # 鎖已釋放：換個空埠能再起
    ecfg.mt4_port = 0
    t, ready, rc = _start(ecfg, tmp_path)
    assert ready.get("up")
    ecfg.stop_file.write_text("x")
    t.join(10)
    assert rc.get("rc") == 0


def test_other_fatal_error_is_not_3_4_5(tmp_path, monkeypatch):
    monkeypatch.setenv("FX_BRIDGE_TOKEN", TOKEN)
    ecfg = _cfg(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("意外")
    monkeypatch.setattr(edge_runner, "make_edge_server", boom)
    with pytest.raises(RuntimeError):                  # 未捕獲 ⟹ Python 以 1 退出
        run(ecfg, ST, symbols=SYMS, project_root=tmp_path)


def test_no_settings_yaml_runs_on_override_only(tmp_path, monkeypatch):
    def no_settings():
        raise FileNotFoundError("settings.yaml")
    monkeypatch.setattr(config, "settings", no_settings)
    tok = tmp_path / "tok"
    tok.write_text(TOKEN)
    over = tmp_path / "over.yaml"
    over.write_text(yaml.safe_dump({
        "edge": {"root": str(tmp_path / "wsroot"), "mt4_port": 0, "status_port": 0, "token_file": str(tok)},
        "bridge": {"symbol_map": {"EURUSD": "EURUSD"}}}))
    monkeypatch.setenv("FX_EDGE_CONFIG", str(over))
    ecfg, st = edge_settings.load(tmp_path)
    assert ecfg.root == tmp_path / "wsroot" and st["bridge"]["symbol_map"] == {"EURUSD": "EURUSD"}
    monkeypatch.setattr(edge_runner, "CONTROL_CHECK_S", 0.2)
    t, ready, rc = _start(ecfg, tmp_path)
    assert ready.get("up")
    ecfg.stop_file.write_text("x")
    t.join(10)
    assert rc.get("rc") == 0


def test_cli_hold_release_idempotent(tmp_path, monkeypatch, capsys):
    from fx.edge import cli
    ecfg = _cfg(tmp_path)
    monkeypatch.setattr(edge_settings, "load", lambda *a, **k: (ecfg, {}))
    cli.cmd_release(None)
    cli.cmd_hold(None)
    cli.cmd_hold(None)
    assert ecfg.hold_file.exists()
    cli.cmd_release(None)
    cli.cmd_release(None)
    assert not ecfg.hold_file.exists()
    out = capsys.readouterr().out
    assert "已建立" in out and "維持" in out and "已刪除" in out and "本來就沒有" in out


# ── B：deploy_edge ──────────────────────────────────────
@pytest.fixture
def host(tmp_path):
    return Host(id="windows-office", host="10.0.0.9", user="fxoffice", identity_file=tmp_path / "id",
                known_hosts_file=tmp_path / "kh", python=r"runtime\python.exe", remote_root=".fx-shadow-worker",
                remote_home="C:/Users/fxoffice", port=22)


ST_MAC = {"edge": {"root": ".edge", "mt4_port": 80, "status_port": 8795, "retention_days": 30,
                   "pull": {"hosts": {"windows-office": {}}}},
          "bridge": {"bind": "127.0.0.1", "port": 8790, "token_file": ".cache/bridge/x.token",
                     "allow_ips": ["192.168.1.75"], "symbol_map": {"EURUSD": "EURUSD"}, "heartbeat_s": 10,
                     "backfill_days": 7, "history_check": True, "source_workstations": {"a": "b"}}}


class FakeRemote:
    """假的 subprocess.run：記錄所有 argv，解碼 EncodedCommand，scp 時當場讀走本機檔。"""

    def __init__(self):
        self.calls, self.scripts, self.uploads = [], [], {}
        self.fail_upload = False

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[0].endswith("scp"):
            if self.fail_upload:
                return subprocess.CompletedProcess(argv, 1, "", f"denied {TOKEN}")
            dest = argv[-1].split(":", 1)[1]
            rel = dest.split(".fx-shadow-worker/", 1)[1]  # 家用主機相對於登入者主目錄，辦公室為完整路徑。
            self.uploads[rel] = Path(argv[-2]).read_bytes()
            return subprocess.CompletedProcess(argv, 0, "", "")
        m = re.search(r"-EncodedCommand (\S+)$", argv[-1])
        script = base64.b64decode(m.group(1)).decode("utf-16-le")
        self.scripts.append(script)
        out = ""
        if "Get-FileHash -LiteralPath $f" in script:
            names = re.findall(r"'([^']+)'", script.split("@(", 1)[1].split(")", 1)[0])
            out = json.dumps({n: hashlib.sha256(self.uploads[n]).hexdigest() if n in self.uploads else None for n in names})
        elif "FxExec build failed" in script:
            out = "ab" * 32
        elif "edge-import-ok" in script:
            out = "edge-import-ok"
        return subprocess.CompletedProcess(argv, 0, out + "\n", "")


@pytest.fixture(autouse=True)
def _local_package_key(monkeypatch):
    # Scope the stand-in to this module. Package tests reuse only the fake transport.
    monkeypatch.setattr(deploy_edge, "package_public_key", lambda: "ab" * 32)


@pytest.fixture
def remote(monkeypatch):
    r = FakeRemote()
    monkeypatch.setattr(deploy_edge.subprocess, "run", r)
    monkeypatch.setattr(deploy_edge.time, "sleep", lambda s: None)
    monkeypatch.setattr(deploy_edge, "load_token", lambda bst, root: TOKEN)
    backend = []
    monkeypatch.setattr(deploy_edge, "_backend_update", lambda h: backend.append(h.id) or {"backend_updated": True, "sha256": "x"})
    r.backend = backend
    return r


def test_override_content(host):
    d = yaml.safe_load(deploy_edge.override_text(host, ST_MAC))
    assert d["edge"]["root"] == "C:/Users/fxoffice/.fx-shadow-worker/.edge"
    assert d["edge"]["bind"] == "127.0.0.1" and d["edge"]["mt4_port"] == 80
    assert d["bridge"]["allow_ips"] == ["127.0.0.1"] and d["bridge"]["history_check"] is False
    assert d["bridge"]["symbol_map"] == {"EURUSD": "EURUSD"} and d["bridge"]["heartbeat_s"] == 10
    assert d["bridge"]["token_file"] == "C:/Users/fxoffice/.fx-shadow-worker/.edge/secret/bridge.token"
    assert "source_workstations" not in d["bridge"] and "pull" not in d["edge"]
    assert "x.token" not in json.dumps(d)                          # Mac 的令牌檔路徑不外流
    assert TOKEN not in deploy_edge.override_text(host, ST_MAC)


def test_plan_lists_files_with_sha_and_no_connection(host, remote, capsys):
    lines = []
    assert deploy_edge.cmd_plan(host, ST_MAC, out=lines.append) == 0
    text = "\n".join(lines)
    assert remote.calls == []
    for _, rel in deploy_edge.static_files():
        assert rel in text
    for rel in ("config/symbols.yaml", "FxExec.cs", "FxExec.manifest", "build.ps1", "config/edge.local.yaml"):
        assert rel in text
    assert hashlib.sha256((deploy_edge.ROOT / "apps/EdgeExec/FxExec.cs").read_bytes()).hexdigest() in text
    assert TOKEN not in text


def test_push_steps_and_token_never_leaks(host, remote, tmp_path):
    out = []
    assert deploy_edge.cmd_push(host, ST_MAC, out=out.append) == 0
    assert remote.backend == ["windows-office"]
    assert remote.uploads[deploy_edge.TOKEN_REL] == TOKEN.encode()
    assert TOKEN.encode() not in remote.uploads[deploy_edge.OVERRIDE_REL]
    assert set(remote.uploads) >= {"config/edge.local.yaml", ".edge/secret/bridge.token", "config/symbols.yaml",
                                   "config/live_routing.yaml", deploy_edge.PACKAGE_PUB_REL,
                                   "FxExec.cs", "FxExec.manifest", "build.ps1"}
    # 令牌不在任何 argv、遠端腳本、輸出裡
    blob = json.dumps(remote.calls) + "\n".join(remote.scripts) + "\n".join(out)
    assert TOKEN not in blob
    assert "-OutputPath $new" in "\n".join(remote.scripts) and "FxExec.exe" in "\n".join(remote.scripts)
    assert any("sha256 核對一致" in line for line in out) and any("FxExec.exe" in line and "sha256" in line for line in out)
    assert not list(Path(tmp_path).glob("fx-edge-deploy-*"))        # 暫存已清


def test_push_upload_failure_scrubs_token_and_stops(host, remote):
    remote.fail_upload = True
    out = []
    assert deploy_edge.cmd_push(host, ST_MAC, skip_backend=True, out=out.append) == 1
    text = "\n".join(out)
    assert TOKEN not in text and "失敗" in text and remote.backend == []


def test_push_detects_remote_hash_mismatch(host, remote, monkeypatch):
    orig = remote.__call__

    def tamper(argv, **kw):
        r = orig(argv, **kw)
        if r.stdout.startswith("{"):
            d = json.loads(r.stdout)
            d["config/symbols.yaml"] = "0" * 64
            r.stdout = json.dumps(d)
        return r
    monkeypatch.setattr(deploy_edge.subprocess, "run", tamper)
    out = []
    assert deploy_edge.cmd_push(host, ST_MAC, skip_backend=True, out=out.append) == 1
    assert "sha256 不符" in "\n".join(out) and "config/symbols.yaml" in "\n".join(out)


def test_push_without_token_aborts(host, remote, monkeypatch):
    monkeypatch.setattr(deploy_edge, "load_token", lambda bst, root: None)
    out = []
    assert deploy_edge.cmd_push(host, ST_MAC, out=out.append) == 1
    assert remote.calls == [] and remote.backend == []


@pytest.mark.parametrize("action,sub", [("status", "status"), ("hold", "hold"), ("release", "release")])
def test_control_commands_are_fixed_templates(host, remote, action, sub):
    deploy_edge.cmd_control(host, action, out=lambda s: None)
    (script,) = remote.scripts
    assert script.endswith(f"-m fx.edge {sub}; exit $LASTEXITCODE")
    assert "runtime\\python.exe" in script and "C:\\Users\\fxoffice" in script


def test_control_rejects_arbitrary_input(host, remote):
    with pytest.raises(KeyError):
        deploy_edge.run_edge_control(host, "status; calc.exe")
    with pytest.raises(SystemExit):
        deploy_edge.main(["--host", "windows-office", "status; calc.exe"])
    with pytest.raises(deploy_edge.DeployError):
        deploy_edge._rel("../x")
    with pytest.raises(deploy_edge.DeployError):
        deploy_edge._rel("a b;c")
    assert remote.calls == []


def test_config_error_exit_code_is_not_hold(tmp_path, monkeypatch):
    """12-13 實戰：令牌讀不到時回 4，面板誤報成「主系統要求暫停」。設定錯誤必須是 6。"""
    from fx.edge.runner import EXIT_CONFIG
    assert EXIT_CONFIG == 6
    src = Path(edge_runner.__file__).read_text(encoding="utf-8")
    assert "return EXIT_CONFIG" in src


def test_windows_servers_bind_exclusively():
    """Windows 上兩個伺服器都不得用 SO_REUSEADDR（會與舊轉接同時監聽 80）。"""
    from fx.edge import server as s
    for cls in (s.EdgeServer, s.StatusServer):
        assert "server_bind" in cls.__dict__
    src = Path(s.__file__).read_text(encoding="utf-8")
    assert "SO_EXCLUSIVEADDRUSE" in src and 'allow_reuse_address = os.name != "nt"' in src


def test_home_market_executor_does_not_inherit_order_or_strategy_permissions(host, remote, tmp_path):
    home = replace(host, id="windows-mt4", remote_home=None, user="mt4ssh")
    settings = {**ST_MAC, "edge": {"shadow": {"enabled": True}, "packages": {"enabled": True},
                                   "gateway": {"enabled": True, "send_enabled": True}}}
    assert deploy_edge.cmd_push(home, settings, out=lambda _: None) == 0
    override = yaml.safe_load(remote.uploads[deploy_edge.OVERRIDE_REL])
    cfg = EdgeConfig.from_settings(override, tmp_path)
    assert cfg.root == tmp_path / ".edge" and cfg.workstation == "windows-mt4"
    assert not any((cfg.gateway_enabled, cfg.gateway_send_enabled, cfg.packages_enabled, cfg.shadow_enabled))
    assert Path(cfg.token_file) == Path(".edge/secret/bridge.token")
    assert any("'Administer:(OI)(CI)R'" in script for script in remote.scripts)
    assert "config/live_routing.yaml" not in remote.uploads
    assert deploy_edge.PACKAGE_PUB_REL not in remote.uploads


@pytest.mark.parametrize("workstation", ["windows-office", "windows-mt4", "branch-west"])
def test_push_builds_same_integrated_panel_for_every_workstation(host, remote, workstation):
    worker = replace(host, id=workstation)
    assert deploy_edge.cmd_push(worker, ST_MAC, out=lambda _: None) == 0
    for src, rel in (("apps/EdgeExec/FxExec.cs", "FxExec.cs"),
                     ("apps/WindowsWorker/FxWorker.cs", "ResearchClient.cs"),
                     ("apps/EdgeExec/FxExec.manifest", "FxExec.manifest"),
                     ("apps/EdgeExec/build.ps1", "build.ps1")):
        assert remote.uploads[rel] == (deploy_edge.ROOT / src).read_bytes()
    (build,) = [script for script in remote.scripts if "FxExec build failed" in script]
    assert ("-File (Join-Path $root 'build.ps1') -OutputPath $new "
            "-ResearchSource (Join-Path $root 'ResearchClient.cs');") in build
