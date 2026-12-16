"""P5 專屬的傳輸時限。只有觀測可直接重試，寫入必須另查工作站回報。"""
from __future__ import annotations

import math
import subprocess
import uuid
from datetime import datetime, timezone

from fx.shadow.edge_cmd import SshRemote, _rel


class Fail(RuntimeError):
    """驗收條件不成立。"""


class Disconnected(Fail):
    """用盡本步斷線預算，不能當作普通條件逾時忽略。"""


def transport_error(exc):
    if isinstance(exc, (Fail, PermissionError, FileNotFoundError)):
        return False
    if isinstance(exc, (OSError, subprocess.TimeoutExpired)):
        return True
    # run_transport 的逾時和 SshRemote 的 SSH/SCP 中斷目前用 RuntimeError 回報。
    from deploy_windows_client import _CONN_MARKERS
    text = str(exc).lower()
    return ("返回碼 255" in text or "逾時（已嘗試" in text
            or any(marker in text for marker in _CONN_MARKERS))


class Window:
    """一個輪詢步驟共用一份斷線預算。交易條件的計時不消耗在等 SSH 上。"""

    def __init__(self, ops, out, seconds):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("斷線時限必須是正數")
        self.ops, self.out, self.seconds = ops, out, seconds
        self.now = getattr(ops, "monotonic", ops.now)
        self.lost = 0.0
        self.write_end = None

    def _log(self, message):
        stamp = datetime.fromtimestamp(self.ops.now(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.out(f"    {stamp} UTC  SSH {message}")

    def _limit(self, end):
        if self.write_end is not None:
            end = min(end, self.write_end)
        if self.now() >= end:
            raise Disconnected(f"SSH 已達本步斷線時限（{self.seconds:g} 秒），操作結果尚未確認")
        if hasattr(self.ops, "deadline"):
            self.ops.deadline = end
        return end

    def read(self, fetch, *, failed_at=None):
        start = failed_at
        delay = 2.0
        while True:
            before = self.now()
            if start is not None and delay == 2.0:
                self._log(f"斷線，已中斷 {before - start:.0f} 秒")
            end = self._limit((before if start is None else start) + self.seconds - self.lost)
            if start is not None:
                self.ops.sleep(max(0, min(delay, end - self.now())))
                delay = min(delay * 2, 30.0)
                self._limit(end)
            try:
                result = fetch()
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                if not transport_error(exc):
                    raise
                if start is None:
                    start = before
                continue
            if start is not None:
                elapsed = self.now() - start
                self._log(f"恢復，斷線 {elapsed:.0f} 秒")
                self.lost += elapsed
            if self.now() > end:
                raise Disconnected(f"SSH 回覆超過本步時限（{self.seconds:g} 秒）")
            return result

    def write(self, send, observe, resolve):
        """ACK 遺失時，resolve 只有在證據確認未投遞時才可回傳 False。"""
        self.write_end = self.now() + self.seconds
        while True:
            self._limit(self.write_end)
            before = self.now()
            try:
                return send()
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                if not transport_error(exc):
                    raise
            state = self.read(observe, failed_at=before)
            while True:
                result = resolve(state)
                if result is not None:
                    break
                self.ops.sleep(max(0, min(3.0, self._limit(self.write_end) - self.now())))
                state = self.read(observe)
            if result is not False:
                return result


class TimedRemote(SshRemote):
    """沿用工作站的連線與速率設定。每次 SCP 和 PowerShell 都受同一剩餘時間限制。"""

    def __init__(self, ops, remote_root):
        super().__init__(ops.host, remote_root=remote_root)
        self.ops = ops
        self.publishing = None

    def put_empty(self, rel):
        # 只有一次性來源改名成功才能觸發工作站。若發布的回覆遺失，
        # 把來源先撤回即可排除延遲抵達的 rename，不能只憑一次查無檔案就重送。
        marker = rel + "." + uuid.uuid4().hex
        super().put_empty(marker)
        self.publishing = marker
        self.rename(marker, rel.rsplit("/", 1)[-1])
        self.publishing = None

    def withdrawn(self):
        if not self.publishing:
            return True
        source = self._path(self.publishing)
        result = self._ps(f"$p={source}; if(Test-Path -LiteralPath ($p+'.cancelled')){{'yes'}}"
                          "elseif(Test-Path -LiteralPath $p){try{[IO.File]::Move($p,$p+'.cancelled');'yes'}"
                          "catch{'no'}}else{'no'}")
        if result.endswith("yes"):
            self.publishing = None
            return True
        return False

    def _ps(self, script, timeout=None):
        return super()._ps(script, timeout=self.ops.remaining(timeout or self.timeout))

    def upload(self, local, rel):
        from deploy_windows_client import run_transport, _transport_failed
        argv = self.host.upload_command(local, f"{self.root}/{_rel(rel)}")
        if self.upload_limit_kbit:
            argv = [argv[0], "-l", str(int(self.upload_limit_kbit)), *argv[1:]]
        result = run_transport(argv, timeout=self.ops.remaining(600), retry=False, kind="scp", label="演練上傳")
        if _transport_failed(result, "scp"):
            raise ConnectionError("演練上傳中斷")
        if result.returncode:
            raise Fail(f"演練上傳失敗（返回碼 {result.returncode}）")
