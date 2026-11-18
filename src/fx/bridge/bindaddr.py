"""接收端綁定地址：配置的局域網 IP 還在本機就用它，否則改用默認路由的當前 IPv4。

只替換「本機網卡上沒有的 IPv4」。0.0.0.0、回環、主機名保持原樣，交給 check_config 拒絕或照舊只綁本機。
辦公室 SSH 轉接連到本機自己的這個地址時，來源 IP 就是它，所以本次進程的允許列表要帶上。
"""
from __future__ import annotations

import ipaddress
import errno
import socket


def resolve_bind(configured: str) -> tuple[str, str | None]:
    """返回 (實際綁定地址, 說明)。說明只在改用了另一個地址時有內容。"""
    text = str(configured).strip()
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return text, None
    if ip.is_loopback or ip.is_unspecified:
        return str(ip), None
    # These are not usable interface destinations. Preserve them so that
    # check_config can reject them instead of silently turning them into a
    # valid default-route address.
    if ip.is_multicast or ip.is_reserved:
        return str(ip), None
    try:
        assigned = _assigned(str(ip))
    except OSError as exc:
        from .httpd import ConfigError
        raise ConfigError(f"無法確認 bridge.bind {text} 是否屬於本機網卡：{exc}") from exc
    if assigned:
        return str(ip), None
    if ip.version != 4:
        return str(ip), None
    current = _default_ipv4()
    if current is None:
        from .httpd import ConfigError
        raise ConfigError(f"bridge.bind {text} 不在本機網卡上，且找不到默認路由的 IPv4")
    return current, f"配置的 {text} 不在本機網卡上，改用當前地址 {current}"


def allow_with_self(allow_ips, bind: str) -> list:
    """非回環的實際綁定地址不在允許列表裡時，只在這次進程內追加。"""
    ips = list(allow_ips or [])
    if not ips:
        return ips
    try:
        ip = ipaddress.ip_address(str(bind))
    except ValueError:
        return ips
    if ip.is_loopback or ip.is_unspecified:
        return ips
    if any(_covers(ip, item) for item in ips):
        return ips
    return ips + [str(ip)]


def apply_bind(bst: dict) -> str | None:
    """就地改寫這次啟動用的 bind 與 allow_ips。不寫回配置文件。"""
    chosen, note = resolve_bind(str(bst.get("bind") or "127.0.0.1"))
    bst["bind"] = chosen
    bst["allow_ips"] = allow_with_self(bst.get("allow_ips"), chosen)
    return note


def _covers(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, item) -> bool:
    try:
        return ip in ipaddress.ip_network(str(item), strict=False)
    except ValueError:
        return False


def _assigned(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    family = socket.AF_INET if addr.version == 4 else socket.AF_INET6
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((ip, 0))
        return True
    except OSError as exc:
        if exc.errno == errno.EADDRNOTAVAIL:
            return False
        raise
    finally:
        sock.close()


def _default_ipv4() -> str | None:
    """不向外發包，只問內核默認路由會用哪個源地址。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("1.1.1.1", 80))
        ip = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if (addr.version != 4 or addr.is_loopback or addr.is_link_local or addr.is_multicast
            or addr.is_unspecified or addr.is_reserved or not (addr.is_private or addr.is_global)):
        return None
    return str(addr)
