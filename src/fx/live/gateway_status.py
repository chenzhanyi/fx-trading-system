"""Display-only interpretation of the current E4 gateway summary."""
from __future__ import annotations


def account_conflict_notice(summary: dict | None) -> str | None:
    """The gateway keeps the original ledger on a same-login server mismatch.

    Only current gate reasons carry that block. Alerts and journal entries can
    outlive recovery and must never be used as current authorization evidence.
    """
    if not isinstance(summary, dict) or summary.get("current") is not True:
        return None
    reasons = summary.get("gate_reasons")
    if not isinstance(reasons, list):
        return None
    if any(isinstance(reason, str) and reason.startswith("最近一份 EA 快照帳戶身份不符：EA 的服務器 ")
           for reason in reasons):
        return "帳號相同，但券商伺服器與原帳本不符。已停止送單，請切回原伺服器並等待重新對帳。"
    return None
