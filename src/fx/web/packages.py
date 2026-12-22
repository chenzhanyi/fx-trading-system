"""真倉頁「策略包」區塊的後端：各工作站的生效版本、各條狀態、最近事件、目標單核對；建立草稿、核准並推送、退回上一版。

邏輯全在 ``fx.live.package_cmd``（與 ``fx package`` 指令同一套），這裡只做請求格式檢查與錯誤轉換。
資格判斷用掛載頁同一個 ``judge``（經 LiveMounts 讀策略庫與影子管道）。
"""
from __future__ import annotations

import re

from ..live import package_cmd as pc
from ..live.gateway_status import account_conflict_notice
from .api import ApiError
from .live_mounts import WORKSTATION_LABELS

PACKAGES_PATH = "/api/packages"
TEXT_MAX = 2000
_PIPE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
EVENT_LABELS = {"received": "已收到", "rejected": "拒收", "staged": "待生效", "entry_effective": "單條生效",
                "active": "全部生效", "rolled_back": "開始退回", "retired_done": "退役完畢",
                "control_rejected": "拒收控制指令", "real_armed": "真倉已開啟", "real_disarmed": "真倉已撤銷"}
TRADE_LABELS = {"demo": "模擬帳戶", "real": "真倉", "contest": "比賽帳戶"}
SEND_TONES = {"sending": "ok", "real_unarmed": "warn", "disabled": "idle", "no_book": "idle", "dry": "warn"}


def gateway_view(g: dict | None) -> dict | None:
    """工作站下單網關回傳的當下帳戶摘要 → 頁面用的幾個欄位（帳戶類型、送單狀態、淨值、系統持倉數）。"""
    if not isinstance(g, dict) or not g.get("login"):
        return None
    if notice := account_conflict_notice(g):
        # A rejected book never updates positions, funds or trading mode.
        return {"login": g["login"], "trade_mode": None, "trade_label": "伺服器不符", "armed": None,
                "send_state": "account_conflict", "send_label": "已停止送單", "send_tone": "fault",
                "equity": None, "currency": None, "positions": None, "foreign": None,
                "new_risk_block": notice, "at": g.get("at")}
    funds = g.get("funds") if isinstance(g.get("funds"), dict) else {}
    return {"login": g.get("login"), "trade_mode": g.get("trade_mode"),
            "trade_label": TRADE_LABELS.get(g.get("trade_mode"), g.get("trade_mode") or "未知"),
            "armed": bool(g.get("armed")), "send_state": g.get("send_state"),
            "send_label": g.get("send_label") or "未知", "send_tone": SEND_TONES.get(g.get("send_state"), "idle"),
            "equity": funds.get("equity"), "currency": g.get("currency"),
            "positions": len(g.get("positions") or []), "foreign": g.get("foreign_tickets") or 0,
            "new_risk_block": g.get("new_risk_block"), "at": g.get("at")}
OUTCOME_LABELS = {"match": "相符", "mismatch": "不符", "skipped": "略過", "unknown": "無法核對", "error": "出錯"}


class PackagesApi:
    def __init__(self, ctx: pc.Context):
        self.ctx = ctx

    def _desk(self, ws) -> pc.Desk:
        if not isinstance(ws, str) or not ws:
            raise ApiError(400, "請先選擇工作站")
        try:
            return pc.Desk(self.ctx, ws)
        except pc.PackageCmdError as e:
            raise ApiError(e.status, str(e)) from None

    @staticmethod
    def _call(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except pc.PackageCmdError as e:
            raise ApiError(e.status, str(e)) from None
        except RuntimeError as e:                      # 遠端連線失敗
            raise ApiError(502, f"連不上工作站：{str(e)[:300]}") from None

    def _view(self, ws: str) -> dict:
        desk = self._desk(ws)
        st = self._call(desk.status)
        for e in st["events"]:
            e["label"] = EVENT_LABELS.get(e.get("event"), e.get("event") or "")
        checks = []
        for pipe, row in sorted((st["checks"]["pipelines"] or {}).items()):
            last = row.get("last") or {}
            checks.append({"pipeline": pipe, "match": row.get("match", 0), "mismatch": row.get("mismatch", 0),
                           "skipped": row.get("skipped", 0), "unknown": row.get("unknown", 0),
                           "last_outcome": last.get("outcome"),
                           "last_label": OUTCOME_LABELS.get(last.get("outcome"), "—"),
                           "last_reason": last.get("reason"), "last_bar": last.get("as_of_bar")})
        drafts = []
        for d in desk.drafts(limit=5):
            drafts.append({"id": d["id"], "created_at": d.get("created_at"), "prev_version": d.get("prev_version"),
                           "eligible_all": d.get("eligible_all"), "approved": d.get("approved"),
                           "entries": [{"strategy_id": e["strategy_id"], "pipeline": e["pipeline"],
                                        "symbol": e["symbol"], "timeframe": e["timeframe"], "magic": e["magic"],
                                        **{k: e[k] for k in ("account_binding", "entry_cap", "mode") if k in e},
                                        "eligible": all(e["eligibility"].values()),
                                        "reasons": ((d.get("notes") or {}).get(e["pipeline"]) or {}).get("reasons")
                                        or []} for e in d.get("entries") or []],
                           "retiring": [{"strategy_id": r["strategy_id"], "pipeline": r["pipeline"]}
                                        for r in d.get("retiring") or []]})
        reported = st["reported"]
        alerts = list(st["alerts"])
        gateway = gateway_view(st.get("gateway"))
        if gateway and gateway["send_state"] == "account_conflict":
            alerts.insert(0, gateway["new_risk_block"])
        for sid, row in ((st.get("gateway") or {}).get("strategies") or {}).items():
            if isinstance(row, dict) and row.get("entry_hold"):
                alerts.append(f"{sid}：{row['entry_hold']}")
        return {"id": ws, "label": WORKSTATION_LABELS.get(ws, ws), "active_version": reported.get("active_version"),
                "staged_version": reported.get("staged_version"), "pushed_version": st["pushed_version"],
                "expected_version": st["expected_version"], "updated_at": reported.get("updated_at"),
                "entries": st["entries"], "events": st["events"][:15], "checks": checks,
                "mismatches": st["checks"]["mismatches"][-10:][::-1], "pending_checks": st["checks"]["pending"],
                "alerts": alerts, "drafts": drafts, "gateway": gateway,
                "can_rollback": bool(reported.get("active_version")) and not reported.get("staged_version")}

    def overview(self) -> tuple[int, dict]:
        names = self._call(pc.workstations, self.ctx)
        return 200, {"workstations": [self._view(ws) for ws in names],
                     "has_key": self.ctx.key_file.exists()}

    def draft(self, body) -> tuple[int, dict]:
        if not isinstance(body, dict):
            raise ApiError(400, "請求格式不對")
        pipes = body.get("pipelines") or []
        if not isinstance(pipes, list) or not all(isinstance(p, str) and _PIPE_RE.fullmatch(p) for p in pipes):
            raise ApiError(400, "管道代號格式不對")
        account = body.get("account")
        if account is not None and not isinstance(account, str):
            raise ApiError(400, "帳戶格式不對")
        d = self._call(self._desk(body.get("workstation")).draft, pipes, account=account or None,
                       entry_rules=body.get("entry_rules"))
        return 200, {"draft": d}

    def approve(self, body) -> tuple[int, dict]:
        if not isinstance(body, dict):
            raise ApiError(400, "請求格式不對")
        special = body.get("special")
        if special is not None and (not isinstance(special, str) or len(special) > TEXT_MAX):
            raise ApiError(400, "特批理由格式不對")
        desk = self._desk(body.get("workstation"))
        out = self._call(desk.approve, body.get("draft"), special=special, push=True)
        return 200, out

    def rollback(self, body) -> tuple[int, dict]:
        if not isinstance(body, dict) or body.get("confirm") is not True:
            raise ApiError(400, "退回需要再確認一次")
        desk = self._desk(body.get("workstation"))
        expect = body.get("from")
        st = desk.reported()
        if expect is not None and expect != st.get("active_version"):
            raise ApiError(409, "工作站目前的版本已經變了，請重新整理後再確認")
        return 200, self._call(desk.rollback)
