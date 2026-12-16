"""家用回傳的部署邊界、接收接管以及端到端與舊轉接的互斥。"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.edge import home, runner, settings
from fx.shadow.hosts import Host


def test_only_start_in_a_confirmed_pure_market_configuration(tmp_path, monkeypatch):
    cfg = settings.EdgeConfig(root=tmp_path, workstation="windows-mt4", token_file="path")
    st = {}
    starts = []
    monkeypatch.setattr(settings, "load", lambda: (cfg, st))
    monkeypatch.setattr(runner, "run", lambda *args: starts.append(args) or 0)
    for key, unsafe in [("workstation", "windows-office"), ("workstation", None), ("bind", "0.0.0.0"),
                        ("gateway_enabled", True), ("gateway_send_enabled", True), ("packages_enabled", True),
                        ("shadow_enabled", True), ("token_file", None)]:
        with monkeypatch.context() as change:
            change.setattr(cfg, key, unsafe)
            assert home.run_receiver() == 4
    cfg.hold_file.parent.mkdir()
    for marker in [cfg.hold_file, cfg.stop_file]:
        marker.touch()
        assert home.run_receiver() == 4 and marker.exists()
        marker.unlink()
    assert not starts
    assert home.run_receiver() == 0 and starts == [(cfg, st)]


def test_assistance_has_a_single_pinned_process_and_observes_restarts(tmp_path, monkeypatch):
    host = Host("windows-mt4", "192.0.2.1", "fx", tmp_path / "key", tmp_path / "hosts",
                python="runtime\\python.exe")
    with pytest.raises(ValueError):
        home.HomeReceiver(host, ".fx & calc")
    for invalid in ("windows-office", "other"):
        with pytest.raises(ValueError):
            home.HomeReceiver(SimpleNamespace(id=invalid), host.remote_root)
    now = [10.0]
    monkeypatch.setattr(home, "time", SimpleNamespace(monotonic=lambda: now[0]))
    children = []

    class Remote:
        def __init__(self, cmd, **options):
            assert cmd[-1] == r"cd /d .fx-shadow-worker && runtime\python.exe -B -u -m fx.edge.home"
            assert "BatchMode=yes" in cmd and "StrictHostKeyChecking=yes" in cmd
            assert options["stdin"] == options["stdout"] == home.subprocess.DEVNULL
            self.done = False
            children.append(self)

        def poll(self):
            return 0 if self.done else None

        def terminate(self):
            self.done = True

        def wait(self, timeout=None):
            assert self.done

    monkeypatch.setattr(home.subprocess, "Popen", Remote)
    supervisor = home.HomeReceiver(host, host.remote_root)
    for report in (None, "mt4_stopped", "listening", "unknown", "normal"):
        assert not supervisor.observe(report)
    assert not children
    assert supervisor.observe("receiver_stopped")
    assert supervisor.observe("receiver_stopped") and len(children) == 1
    children[-1].done = True
    assert not supervisor.observe("receiver_stopped")
    now[0] += 61
    assert not supervisor.observe("mt4_stopped")
    assert supervisor.observe("receiver_stopped") and len(children) == 2
    supervisor.close()
    assert all(c.done for c in children)


def test_windows_home_launcher_never_runs_both_paths(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import bridge_ssh_relay as entry
    from fx.bridge import sshrelay
    from fx.edge import pull

    hosts = {}
    monkeypatch.setattr(entry.config, "settings", lambda: {"edge": {"pull": {"hosts": hosts}}})
    monkeypatch.setattr(sshrelay, "main", lambda args: ("relay", args))
    monkeypatch.setattr(pull, "main", lambda host: ("pull", host))
    assert entry.main(["windows-mt4"]) == ("relay", ["windows-mt4"])
    with pytest.raises(SystemExit):
        entry.main(["windows-office"])
    for invalid in [None, {}, {"market_only": 1}, {"market_only": False}]:
        hosts["windows-mt4"] = invalid
        with pytest.raises(SystemExit):
            entry.main(["windows-mt4"])
    hosts["windows-mt4"] = {"market_only": True}
    assert entry.main(["windows-mt4"]) == ("pull", "windows-mt4")
