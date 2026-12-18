"""Conservative, read-only visibility for the home Demo connection."""
from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
import re
import subprocess
import time
from threading import Lock, Thread

HOME_WORKER = "windows-mt4"
DEMO_SOURCE = "fxcm-usddemo02"
HOME_SOURCES = frozenset({DEMO_SOURCE, HOME_WORKER})
PROBE_FRESH_S = 60


def pipeline_is_offline(config: dict, visibility: dict) -> bool:
    """Annotate a Demo ledger offline unless a selected non-Demo feed is still current."""
    status = visibility.get("pipeline_status") or {}
    if (visibility.get("offnetwork") and config.get("source") in HOME_SOURCES
            and status.get("last_bar_source") not in (None, *HOME_SOURCES)
            and status.get("last_bar_backfill") is False):
        try:
            stamp = datetime.fromisoformat(status["last_bar_time"].replace("Z", "+00:00")).timestamp()
            now = float(visibility.get("now", time.time()))
            freshness = float(visibility.get("feed_fresh_s", 180))
            if -5 <= now - (stamp + 60) <= freshness:
                return False
        except (KeyError, AttributeError, TypeError, ValueError):
            pass
    return bool(visibility.get("offnetwork") and config.get("source") in HOME_SOURCES)


def _read_default_route_ipv4() -> str | None:
    """Return the default-route interface IPv4 address on macOS."""
    try:
        route = subprocess.run(["/sbin/route", "-n", "get", "default"], capture_output=True,
                               text=True, timeout=1, check=True).stdout
        match = re.search(r"^\s*interface:\s*(\S+)\s*$", route, re.MULTILINE)
        if not match:
            return None
        interface = match.group(1)
        address = subprocess.run(["/usr/sbin/ipconfig", "getifaddr", interface], capture_output=True,
                                 text=True, timeout=1, check=True).stdout.strip()
        ipaddress.IPv4Address(address)
        return address
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


_ROUTE_LOCK = Lock()
_ROUTE_VALUE: str | None = None
_ROUTE_CHECKED = 0.0
_ROUTE_BUSY = False


def _refresh_default_route():
    global _ROUTE_VALUE, _ROUTE_CHECKED, _ROUTE_BUSY
    value = _read_default_route_ipv4()
    with _ROUTE_LOCK:
        _ROUTE_VALUE = value
        _ROUTE_CHECKED = time.monotonic()
        _ROUTE_BUSY = False


def default_route_ipv4(*, now: float | None = None) -> str | None:
    """Return a cached route and refresh it in the background; API calls never wait."""
    global _ROUTE_BUSY
    with _ROUTE_LOCK:
        if time.monotonic() - _ROUTE_CHECKED > 10 and not _ROUTE_BUSY:
            _ROUTE_BUSY = True
            Thread(target=_refresh_default_route, daemon=True, name="home-route-check").start()
        return _ROUTE_VALUE


def evaluate(*, home_network: str | None, worker_host: str | None, worker_probe: dict | None,
             demo_source: dict | None, default_route: str | None, vpn_host: str | None = None,
             now: float | None = None) -> dict:
    """Only declare off-network when all three independent signals are known and true."""
    now = time.time() if now is None else now
    try:
        home_network_obj = ipaddress.ip_network(home_network, strict=True)
        if home_network_obj.version != 4:
            raise ValueError
    except (TypeError, ValueError):
        home_network_obj = None
    try:
        home_host_ip = ipaddress.ip_address(worker_host)
        if home_host_ip.version != 4 or home_network_obj is None:
            raise ValueError
    except (TypeError, ValueError):
        home_host_ip = None
    try:
        vpn_host_ip = ipaddress.ip_address(vpn_host) if vpn_host is not None else None
        if vpn_host_ip is not None and vpn_host_ip.version != 4:
            raise ValueError
    except (TypeError, ValueError):
        vpn_host_ip = None
    host_on_lan = bool(home_host_ip is not None and home_host_ip in home_network_obj)
    host_on_vpn = bool(home_host_ip is not None and vpn_host_ip is not None and home_host_ip == vpn_host_ip)
    host_known = host_on_lan or host_on_vpn

    probe_failed = False
    checked = None
    probe_known = False
    if worker_probe and worker_probe.get("state") in {"offline", "ready", "incompatible", "ssh_online"}:
        checked = worker_probe.get("last_checked")
        try:
            stamp = datetime.fromisoformat(checked.replace("Z", "+00:00")).timestamp()
            fresh = -5 <= now - stamp <= PROBE_FRESH_S
        except (AttributeError, TypeError, ValueError):
            fresh = False
        probe_known = fresh
        transport_error = worker_probe.get("error") in {"timeout", "ssh_failed"}
        probe_failed = worker_probe.get("state") == "offline" and transport_error and fresh

    heartbeat_expired = False
    heartbeat_known = False
    stopped_at = None
    if demo_source and demo_source.get("age_s") is not None:
        timeout_s = demo_source.get("timeout_s")
        age_s = demo_source.get("age_s")
        heartbeat_expired = demo_source.get("state") == "offline"
        heartbeat_known = heartbeat_expired or demo_source.get("state") in {"online", "broker_down"}
        stopped_at = demo_source.get("last_heartbeat") or demo_source.get("last_seen")

    route_outside = None
    if default_route is not None and host_known:
        try:
            route_outside = ipaddress.ip_address(default_route) not in home_network_obj
        except (ValueError, TypeError):
            route_outside = None

    known = host_known and probe_known and heartbeat_known and route_outside is not None
    offline = bool(known and probe_failed and heartbeat_expired and route_outside)
    state = "offline" if offline else "not_offnetwork" if known else "unknown"
    worker_connection = ("vpn" if host_on_vpn and probe_known and worker_probe.get("state") in {"ready", "ssh_online"}
                         else "home_lan" if host_on_lan and probe_known and worker_probe.get("state") in {"ready", "ssh_online"}
                         else None)
    return {"state": state, "offnetwork": offline, "now": now,
            "worker_connection": worker_connection,
            "stopped_at": stopped_at if offline else None,
            "signals": {"home_unreachable": probe_failed, "demo_timed_out": heartbeat_expired,
                        "outside_home_network": route_outside},
            "probe_checked_at": checked if worker_probe else None}
