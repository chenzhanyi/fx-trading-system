"""Advance the opt-in portfolio simulation independently of dashboard visits."""
from datetime import datetime, timezone
import threading
from types import SimpleNamespace

from .account import MANUAL_MODES
from .cli import _account
from .config import Config


def validate_guard_change(snapshot, mode, revision):
    if snapshot.get("enabled") is not True:
        raise ValueError(snapshot.get("error") or "組合模擬帳戶已停用")
    current = snapshot.get("mode")
    current_revision = snapshot.get("revision")
    if current not in MANUAL_MODES or type(current_revision) is not int or current_revision < 0:
        raise ValueError("等待組合模擬帳戶完成首次巡檢後再試")
    if type(revision) is not int or revision < 0:
        raise ValueError("缺少有效的護欄版本")
    if revision != current_revision:
        raise ValueError("護欄狀態已更新，請重新確認")
    if mode not in MANUAL_MODES:
        raise ValueError("未知的組合模擬護欄")
    if snapshot.get("error") and MANUAL_MODES.index(mode) <= MANUAL_MODES.index(current):
        raise ValueError("巡檢異常期間只可收緊人工護欄，放寬須等候巡檢恢復")


class PortfolioMonitor:
    def __init__(self, settings, root):
        self.settings, self.root = settings, root
        self.config_error = None
        try:
            self.cfg = Config.from_settings(settings)
        except ValueError as exc:
            self.cfg = None
            self.config_error = f"組合模擬設定無法使用。{exc}。請修正設定並重新啟動控制台。"
        self.snapshot = {"enabled": self.cfg is not None and self.cfg.enabled, "mode": None, "revision": None,
                         "included": {}, "observed_at": None, "error": self.config_error}
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.account = None

    def _account(self):
        if self.account is None:
            self.account, _ = _account(SimpleNamespace(database=None, shadow_dir=None), self.cfg,
                                       self.settings, self.root, need_pause_evidence=True)
        return self.account

    def _publish(self, result, *, error=None):
        state = result["state"]
        observed = state.get("last_observation_now")
        self.snapshot = {"enabled": True, "mode": state.get("manual_mode", "allow"),
                         "revision": state.get("manual_revision", 0),
                         "observed_at": (datetime.fromtimestamp(observed / 1e9, timezone.utc).isoformat()
                                         if observed else None),
                         "equity": state.get("equity"), "included": state.get("included", {}),
                         "ready": state.get("ready"), "halted": state.get("halted"),
                         "daily_locked": state.get("daily_locked", False),
                         "open_positions": len(state.get("positions") or {}),
                         "blocked_signals": len(state.get("blocked_signals") or {}), "error": error}
        return self.snapshot

    def observe(self):
        with self.lock:
            if not self.snapshot["enabled"]:
                return self.snapshot
            try:
                return self._publish(self._account().advance(state_only=True))
            except Exception as exc:
                self.snapshot = {**self.snapshot, "error": str(exc)[:240] or type(exc).__name__}
                return self.snapshot

    def change(self, mode, revision):
        with self.lock:
            validate_guard_change(self.snapshot, mode, revision)
            result = self._account().manual_mode(mode, revision)
            return self._publish(result, error=self.snapshot.get("error"))

    def start(self):
        if self.snapshot["enabled"] and self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True, name="shadow-portfolio")
            self.thread.start()

    def _run(self):
        while not self.stop_event.is_set():
            self.observe()
            self.stop_event.wait(60)

    def close(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
