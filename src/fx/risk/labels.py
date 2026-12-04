"""Human-facing labels for stable account decision codes."""

_LABELS = {
    "halted": "帳戶全停",
    "manual_reduce_only": "人工護欄只允許減倉、平倉及維護保護單",
    "manual_halted": "人工已停止組合模擬的新入場",
    "recovery_pending": "帳戶恢復核對未完成",
    "invalid_data": "訊號或帳戶資料不合法",
    "unknown_symbol": "不支援的品種",
    "market_unavailable": "行情不可用或尚未收到",
    "market_stale": "行情超過陳舊時限",
    "signal_expired": "訊號已超過有效期",
    "daily_loss_limit": "觸及每日虧損限額",
    "max_drawdown": "觸及峰值回撤全停線",
    "max_positions": "超過最大持倉數",
    "single_trade_risk": "單筆止損風險超限",
    "total_open_risk": "未平倉止損風險合計超限",
    "usd_short_exposure": "做空美元名義曝險超限",
    "usd_long_exposure": "做多美元名義曝險超限",
    "channel_excluded": "管道未納入帳戶",
    "accepted": "接受",
}


def reason_label(code: str | None) -> str:
    if not code:
        return "接受"
    return _LABELS.get(code, code)
