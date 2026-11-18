"""綁定地址：配置的局域網 IP 不在本機時，改用默認路由的當前 IPv4。"""
import pytest
import errno

from fx.bridge import bindaddr
from fx.bridge.httpd import ConfigError


def test_keeps_configured_address_when_it_is_local(monkeypatch):
    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: ip == "192.168.1.162")
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: pytest.fail("不該查默認路由"))
    assert bindaddr.resolve_bind("192.168.1.162") == ("192.168.1.162", None)


def test_uses_current_address_when_configured_is_absent(monkeypatch):
    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: False)
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: "172.20.10.2")
    ip, note = bindaddr.resolve_bind("192.168.1.162")
    assert ip == "172.20.10.2"
    assert "192.168.1.162" in note and "172.20.10.2" in note


@pytest.mark.parametrize("configured", ["127.0.0.1", "::1", "0.0.0.0", "::", "my-mac.local"])
def test_does_not_rewrite_loopback_unspecified_or_hostname(configured, monkeypatch):
    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: pytest.fail(ip))
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: pytest.fail("不該查默認路由"))
    assert bindaddr.resolve_bind(configured)[0] == configured
    assert bindaddr.resolve_bind(configured)[1] is None


def test_does_not_replace_absent_ipv6_with_ipv4(monkeypatch):
    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: False)
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: pytest.fail("不該改成 IPv4"))
    assert bindaddr.resolve_bind("2001:db8::1") == ("2001:db8::1", None)


@pytest.mark.parametrize("configured", ["224.0.0.1", "255.255.255.255"])
def test_invalid_ipv4_is_not_rewritten_to_bypass_config_check(configured, monkeypatch):
    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: False)
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: "172.20.10.2")
    resolved, _ = bindaddr.resolve_bind(configured)
    assert resolved == configured
    assert httpd_errors(resolved)


def httpd_errors(bind):
    from fx.bridge.httpd import check_config
    return check_config(bind, 8790, "long-enough-test-token", [])


def test_missing_default_route_raises(monkeypatch):
    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: False)
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: None)
    with pytest.raises(ConfigError):
        bindaddr.resolve_bind("192.168.1.162")


def test_socket_bind_permission_error_is_not_treated_as_absent_address(monkeypatch):
    class DeniedSocket:
        def bind(self, _address):
            raise OSError(errno.EPERM, "permission denied")
        def close(self):
            pass
    monkeypatch.setattr(bindaddr.socket, "socket", lambda *args, **kwargs: DeniedSocket())
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: "172.20.10.2")
    with pytest.raises(ConfigError, match="無法確認"):
        bindaddr.resolve_bind("192.168.1.162")


def test_link_local_is_not_a_replacement(monkeypatch):
    monkeypatch.setattr(bindaddr.socket, "socket", _fake_udp("169.254.1.1"))
    assert bindaddr._default_ipv4() is None


def test_private_default_route_is_usable(monkeypatch):
    monkeypatch.setattr(bindaddr.socket, "socket", _fake_udp("172.20.10.2"))
    assert bindaddr._default_ipv4() == "172.20.10.2"


def test_allow_with_self_adds_only_the_new_unicast_address():
    assert bindaddr.allow_with_self(["192.168.1.75"], "172.20.10.2") == ["192.168.1.75", "172.20.10.2"]
    assert bindaddr.allow_with_self(["192.168.1.75", "172.20.10.2"], "172.20.10.2") == ["192.168.1.75", "172.20.10.2"]
    assert bindaddr.allow_with_self(["172.20.10.0/28"], "172.20.10.2") == ["172.20.10.0/28"]
    assert bindaddr.allow_with_self(["192.168.1.75"], "127.0.0.1") == ["192.168.1.75"]
    assert bindaddr.allow_with_self([], "172.20.10.2") == []


def test_apply_bind_updates_this_process_only(monkeypatch):
    monkeypatch.setattr(bindaddr, "_assigned", lambda ip: False)
    monkeypatch.setattr(bindaddr, "_default_ipv4", lambda: "172.20.10.2")
    bst = {"bind": "192.168.1.162", "allow_ips": ["192.168.1.75", "192.168.1.162"]}
    note = bindaddr.apply_bind(bst)
    assert bst["bind"] == "172.20.10.2"
    assert bst["allow_ips"] == ["192.168.1.75", "192.168.1.162", "172.20.10.2"]
    assert "172.20.10.2" in note


def _fake_udp(ip):
    class Sock:
        def connect(self, addr):
            return None
        def getsockname(self):
            return (ip, 1)
        def close(self):
            return None
    return lambda *args, **kwargs: Sock()
