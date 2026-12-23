"""Generation views and the explicit command set shared by the service and injected test flows."""
from __future__ import annotations

import re

from . import state
from .flow import FlowError

CODE = r"([a-z][a-z0-9_]{0,47})"
DETAIL = re.compile(r"/api/gen/" + CODE + r"(/repair)?")
ACTION = re.compile(r"/api/gen/" + CODE + r"/(ruling|freeze|rerun|repair)")
REGENERATE = re.compile(r"/api/gen/" + CODE + r"/regenerate")
PLAN = "/api/inbox/plan"
REPAIRS = "/api/inbox/repairs"


def _availability(flow, row):
    code = row.get("code")
    why = None
    if flow is None:
        why = "策略生成沒有啟用"
    elif not code:
        why = "尚未產生生成流程"
    else:
        try:
            if not isinstance(state.read(flow.code_dir(code)), dict):
                why = "生成流程記錄格式無法讀取"
        except FlowError as exc:
            why = "策略代號格式不對" if exc.status == 400 else "生成流程記錄不存在或格式無法讀取"
    row.update(flow_available=why is None, flow_missing_reason=why)


def view(flow, inbox, drop, path, key=None):
    if path == "/api/gen":
        return flow.list()
    if path == "summary":
        return flow.status_snapshot()
    if match := REGENERATE.fullmatch(path):
        from .regeneration import preview
        return preview(flow, match[1])
    if match := DETAIL.fullmatch(path):
        return flow.repair_source(match[1]) if match[2] else flow.detail(match[1])
    if path == "/api/inbox/summary":
        return inbox.summary()
    if path == "/api/inbox/drop":
        return drop.status() if drop else {"enabled": False}
    if path == "/api/inbox":
        result = inbox.list()
        for row in result.get("ideas", []):
            _availability(flow, row)
        return result
    if path == "/api/inbox/idea":
        result = inbox.detail(key)
        _availability(flow, result)
        return result
    if path == PLAN:
        result = inbox.plan.status()
        result["repairs"] = inbox.repairs.snapshot()
        for section in (result.get("plan"), result.get("last")):
            if isinstance(section, dict):
                for row in section.get("items") or []:
                    _availability(flow, row)
        return result
    raise FlowError(404, "找不到這項生成或收件資料")


def change(flow, inbox, path, body, *, plan_id=None):
    if match := REGENERATE.fullmatch(path):
        from .regeneration import regenerate
        return regenerate(flow, match[1], body)
    if path == "/api/gen/import":
        return flow.import_items(body.get("items"), bool(body.get("auto_freeze")))
    if path == "/api/gen/start":
        return flow.start(body.get("codes"))
    if path == "/api/gen/cancel":
        return flow.cancel(body.get("codes"))
    if path == "/api/gen/resume":
        return flow.resume_queue()
    if path == "/api/gen/provider":
        return flow.select_provider(body.get("provider"))
    if path == "/api/gen/agents":
        return flow.select_agents(body.get("roles"))
    if match := ACTION.fullmatch(path):
        code, act = match.groups()
        if act == "repair":
            return flow.save_repair(code, body)
        if act == "ruling":
            return flow.submit_ruling(code, body)
        if act == "freeze":
            return flow.request_freeze(code)
        step = body.get("step")
        if not isinstance(step, str):
            raise FlowError(400, "沒有指明重跑哪一步")
        if step == "verify":
            return flow.rerun(code, step, review_revision=body.get("review_revision"))
        return flow.rerun(code, step)
    if path == "/api/inbox/scan":
        return inbox.rescan()
    if path == REPAIRS:
        if set(body) != {"ids"}:
            raise FlowError(400, "請從待核實原稿中選擇文件。")
        return inbox.repairs.enqueue(body["ids"])
    if path == REPAIRS + "/cancel":
        return inbox.repairs.cancel_waiting(body.get("revision"))
    if path == "/api/inbox/mark":
        return inbox.mark(body.get("keys"), body.get("mark"))
    if path == PLAN:
        return inbox.create(body.get("keys"), body.get("settings"))
    if path.startswith(PLAN + "/"):
        actions = {"pause": inbox.plan.pause, "resume": inbox.plan.resume, "cancel": inbox.plan.cancel}
        if action := actions.get(path.removeprefix(PLAN + "/")):
            return action(expected_id=plan_id) if plan_id is not None else action()
    raise FlowError(404, "找不到這項生成或收件操作")
