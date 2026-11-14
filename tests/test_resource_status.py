import json

import pytest

from fx.shadow import hosts


def _host():
    return hosts.load_hosts({"shadow": {"workers": {"win": {
        "host": "worker.example", "user": "fxoffice",
        "identity_file": "~/.ssh/id_ed25519", "known_hosts_file": "~/.ssh/known_hosts",
    }}}})["win"]


@pytest.mark.parametrize("policy,applied,expected", [
    ("enabled", True, "light"),
    ("enabled", False, None),
    ("disabled", True, None),
    ("unknown", True, None),
    (None, True, None),
    ("enabled", 1, None),
])
def test_probe_only_exposes_light_profile_for_valid_applied_policy(monkeypatch, policy, applied, expected):
    reply = {"ok": True, "protocol": 1, "platform": "Windows", "host": "office-pc",
             "deps_sha256": "a" * 64, "resource_policy": policy,
             "resource_limits_applied": applied}

    class Completed:
        returncode = 0
        stdout = json.dumps(reply)

    monkeypatch.setattr(hosts.subprocess, "run", lambda *args, **kwargs: Completed())
    result = hosts.probe(_host())
    assert result.get("resource_profile") == expected


def test_probe_legacy_reply_omits_resource_profile(monkeypatch):
    class Completed:
        returncode = 0
        stdout = json.dumps({"ok": True, "protocol": 1, "platform": "Windows",
                             "host": "office-pc", "deps_sha256": "b" * 64})

    monkeypatch.setattr(hosts.subprocess, "run", lambda *args, **kwargs: Completed())
    assert "resource_profile" not in hosts.probe(_host())
