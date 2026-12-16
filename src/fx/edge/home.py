"""家用工作站沿用既有的管理服務名稱，只有顯式選用純行情模式才接管寄件匣。"""
from __future__ import annotations

import subprocess
import sys
import time


def market_only(settings: dict) -> bool:
    hosts = ((settings.get("edge") or {}).get("pull") or {}).get("hosts") or {}
    home = hosts.get("windows-mt4")
    return isinstance(home, dict) and home.get("market_only") is True


class HomeReceiver:
    """桌面 FxExec 尚未就緒時，另開行情接收會話。串流重連不會連帶重啟接收器。"""

    def __init__(self, host, remote_root):
        from ..shadow.hosts import _remote_arg

        if host.id != "windows-mt4" or not host.enabled:
            raise ValueError("純行情接收只支援家用工作站")
        root = _remote_arg(host.home_path(remote_root).replace("/", "\\"))
        python = _remote_arg(host.python)
        command = f"cd /d {root} && {python} -B -u -m fx.edge.home"
        self.argv = [*host._base_command(batch=True)[:-1], "-o", "ServerAliveCountMax=3", host.destination, command]
        self.child = None
        self.retry_at = 0.0

    def observe(self, status):
        if self.child is not None:
            if self.child.poll() is None:
                return True
            self.child = None
        if status != "receiver_stopped" or time.monotonic() < self.retry_at:
            return False
        self.retry_at = time.monotonic() + 60
        try:
            self.child = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        except OSError as exc:
            print(f"家用行情接收會話未啟動 {type(exc).__name__}", file=sys.stderr)
            return False
        return True

    def close(self):
        if self.child is None or self.child.poll() is not None:
            return
        self.child.terminate()
        try:
            self.child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()


def run_receiver():
    """工作站入口只使用核對過的同一份設定。保留執行器的 hold 與單寫入者鎖。"""
    from .runner import run
    from .settings import load

    cfg, settings = load()
    if (cfg.workstation != "windows-mt4" or cfg.bind != "127.0.0.1" or not cfg.token_file
            or cfg.gateway_enabled or cfg.gateway_send_enabled or cfg.packages_enabled or cfg.shadow_enabled
            or cfg.hold_file.exists() or cfg.stop_file.exists()):
        print("未啟動家用行情接收，請檢查工作站及純行情設定或暫停標記", file=sys.stderr)
        return 4
    return run(cfg, settings)


if __name__ == "__main__":
    raise SystemExit(run_receiver())
