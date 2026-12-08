"""AI 補完模式的自動推進（用戶 2026-12-08 裁定）：ai 任務永不停下等人——補規則／重寫實現／重試，用完預算就淘汰。

驅動方式與 test_genflow 相同：假的 claude 可執行文件 + 假工具，不聯網、不調模型、不碰真 strategies/。
"""
from __future__ import annotations

import json
import random

import pytest

from fx.genflow import flow as fl, state as stt
from fx.inbox.service import conversion_of

from test_genflow import OK, Env, _review_result, _UNCLEAR, _ALL_OK, _CLAUSE

BLOCKED = {"result": "停下。\n```結論JSON\n{\"status\": \"blocked\", \"issues\": [\"E1 的「上穿」用收盤價還是最高價？\"]}\n```"}


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ai_autopilot=True, ai_retry_backoff_s=[0])          # 出錯重試不等待，測試裡直接跑完
    yield e
    e.flow.shutdown()


def _steps(st):
    return [x["step"] for x in st["steps"]]


def _task(call):
    return call["argv"][call["argv"].index("-p") + 1]


# 1. 寫實現受阻 → 自動補規則（標明來源）→ 重寫 → 抽查
def test_impl_blocked_fills_rules_and_continues(env):
    env.plan({**OK, "impl": [BLOCKED, OK["impl"][0]]})
    d = env.imp("blocked_ai", ruling_mode="ai")
    st = env.run(d.name)
    assert st["state"] == "freezable" and _steps(st) == ["sheet", "impl", "ruling", "impl", "review"]
    assert st["rule_fill_rounds"] == 1
    doc = sorted((d / "來源").glob("裁定-*.md"))[0].read_text(encoding="utf-8")
    assert "<!-- 批量授權 AI 補完 -->" in doc and "寫實現受阻時停下來報告的問題" in doc and "E1 的「上穿」" in doc
    assert "E1 的「上穿」" in _task(env.calls("ruling")[0])


# 1'. 補規則預算由「抽查規則含糊」與「寫實現受阻」共用，用完淘汰
def test_rule_fill_budget_is_shared_between_review_unclear_and_impl_blocked(env):
    env.plan({**OK, "impl": [OK["impl"][0], BLOCKED], "review": [_UNCLEAR]})
    d = env.imp("shared_budget", ruling_mode="ai")
    st = env.run(d.name)
    assert _steps(st) == ["sheet", "impl", "review"] + ["ruling", "impl"] * 3
    assert st["state"] == "eliminated" and st["rule_fill_rounds"] == fl.RULE_FILL_MAX_ROUNDS == 3
    assert st["eliminated"]["stage"] == "impl_blocked" and "AI 補規則已用 3 輪" in st["state_note"]
    heads = [p.read_text(encoding="utf-8") for p in (d / "來源").glob("裁定-*.md")]
    assert len(heads) == 3 and sum("抽查發現規則含糊" in h for h in heads) == 1
    assert sum("寫實現受阻時停下來報告的問題" in h for h in heads) == 2


# 3. 出錯／沒結論：重試同一步 2 次（沿用 auto_retries），用完淘汰
def test_failure_retries_same_step_twice_then_eliminates(env):
    env.tools.verify_result = {"passed": False, "n_trades": 3, "zero_trades": False, "text": "截斷測試不同",
                               "checks": [{"name": "截斷測試", "passed": False, "detail": "第 2 個截斷點不同"}]}
    d = env.imp("verify_fail", ruling_mode="ai", auto_retry=True)
    st = env.run(d.name)
    assert _steps(st) == ["sheet", "impl", "impl", "impl"]
    assert st["state"] == "eliminated" and st["auto_retries"] == fl.FAIL_RETRY_MAX == 2
    assert st["eliminated"]["stage"] == "impl_failed" and "截斷測試" in st["state_note"]
    assert not env.flow.can_auto_retry(dict(st, state="impl_failed", auto_retries=0))   # 舊的單次重試不重複排


# 5. 退避：預設等待一段時間才重試；到期前掃描不動，到期後排入
def test_failure_retry_waits_for_backoff_before_scan_enqueues(tmp_path):
    e = Env(tmp_path, ai_autopilot=True, ai_retry_backoff_s=[3600], ai_scan_interval_s=3600)
    try:
        e.plan({**OK, "review": [{"result": "忘了寫結論"}, _ALL_OK]})
        d = e.imp("backoff", ruling_mode="ai")
        st = e.run(d.name)
        assert st["state"] == "review_failed" and st["auto_next_at"] and len(e.calls("review")) == 1
        assert e.flow.ai_scan() == [] and stt.read(d)["state"] == "review_failed"
        stt.update(d, auto_next_at="2000-01-01T00:00:00+00:00")
        assert e.flow.ai_scan() == [d.name]
        assert e.flow.wait_idle(60)
        st = stt.read(d)
        assert st["state"] == "freezable" and st["auto_retries"] == 1 and len(e.calls("review")) == 2
        assert e.tools.calls.count(("sample", d.name, 5, e.cfg.verify_start, e.cfg.verify_end)) == 2  # 重跑抽查重新抽樣
    finally:
        e.flow.shutdown()


# 用戶取消不自動；人工模式保持現狀
def test_cancelled_and_manual_mode_are_not_advanced(env):
    d = env.imp("cancel_ai", ruling_mode="ai")
    stt.update(d, state="cancelled", last_step="impl")
    m = env.imp("manual_fail")
    env.tools.verify_result = {"passed": False, "n_trades": 3, "zero_trades": False, "text": "", "checks": []}
    st = env.run(m.name)
    assert st["state"] == "impl_failed" and _steps(st) == ["sheet", "impl"]
    assert not env.flow.ai_will_advance(stt.read(d)) and not env.flow.ai_will_advance(st)
    assert env.flow.ai_scan() == []
    assert stt.read(d)["state"] == "cancelled" and stt.read(m)["state"] == "impl_failed"


def test_manual_mode_mismatch_still_waits_for_the_user(env):
    env.plan({**OK, "review": [_review_result([{"trade": "101", "verdict": "不符合", "reason": "止損價不對"},
                                               {"trade": "102", "verdict": "符合", "reason": "x"},
                                               {"trade": "103", "verdict": "符合", "reason": "x"}])]})
    d = env.imp("manual_bad")
    st = env.run(d.name)
    assert st["state"] == "review_mismatch" and _steps(st) == ["sheet", "impl", "review"]
    assert env.flow.list()["tasks"][0]["state"] == "review_mismatch"


# 4. 淘汰：安靜分組、顯示原因；手動重跑任一步並把預算歸零
def test_eliminated_is_quiet_and_manual_rerun_resets_budgets(env):
    env.plan({**OK, "review": [_UNCLEAR, _ALL_OK]})
    d = env.imp("elim", ruling_mode="ai")
    assert env.run(d.name)["state"] == "freezable"
    stt.update(d, state="eliminated", state_note="已淘汰（停在「抽查不符」）：測試", rule_fill_rounds=3, mismatch_rounds=2,
               auto_retries=2, ai_fill_rounds=1, eliminated={"stage": "review_mismatch"})
    row = env.flow.list()["tasks"][0]
    assert row["state"] == "eliminated" and row["state_label"] == "已淘汰" and "測試" in row["state_note"]
    assert row["actions"]["start"] is None and set(row["actions"]["rerun"]) == {"sheet", "impl", "review"}
    assert stt.review_freeze_issue(stt.read(d))
    assert conversion_of(stt.read(d))["outcome"] == "eliminated"
    env.flow.rerun(d.name, "review")
    assert env.flow.wait_idle(60)
    st = stt.read(d)
    assert st["state"] == "freezable" and st["eliminated"] is None
    assert (st["rule_fill_rounds"], st["mismatch_rounds"], st["auto_retries"], st["ai_fill_rounds"]) == (0, 0, 0, 0)


# 6. 啟動／定期掃描：只撿 ai 模式、可自動推進且還有預算的；隊列滿就不再排；計數器沒有的從 0 算
def test_startup_scan_picks_only_ai_tasks_with_budget(tmp_path):
    e = Env(tmp_path, ai_autopilot=True, ai_retry_backoff_s=[0], max_parallel=2)
    e.flow.shutdown()
    e.start_flow(workers=False)
    flow = e.flow

    def task(code, mode, **st):
        d = e.imp(code, ruling_mode=mode)
        for k in ("auto_retries", "ai_fill_rounds"):
            if k not in st:
                st.setdefault(k, None)
        stt.update(d, **st)
        return d

    old = task("old_fail", "ai", state="review_failed", last_step="review", auto_retries=None, steps=[{"step": "review"}])
    spent = task("spent", "ai", state="review_failed", last_step="review", auto_retries=2, state_note="抽查沒有結論")
    manual = task("manual_fail", "manual", state="review_failed", last_step="review")
    frozen = task("done_ai", "ai", state="frozen")
    blocked = task("blocked_old", "ai", state="impl_blocked", last_step="impl", blocked_issues=["E2 哪根 K 線？"])
    third = task("third", "ai", state="impl_failed", last_step="impl")
    touched = flow.ai_scan()
    queued = [c for c, _ in flow._queue]
    assert len(queued) == 2 and set(queued) <= {"old_fail", "blocked_old", "third"}       # 每輪最多 max_parallel 項
    assert stt.read(spent)["state"] == "eliminated" and "spent" in touched
    assert stt.read(manual)["state"] == "review_failed" and stt.read(frozen)["state"] == "frozen"
    assert ("old_fail", "review") in flow._queue and stt.read(old)["auto_retries"] == 1
    assert ("blocked_old", "ruling") in flow._queue and stt.read(blocked)["rule_fill_rounds"] == 1
    assert stt.read(third)["state"] == "impl_failed"                                   # 下一輪再排
    flow._queue.clear(); flow._active.clear()
    flow.ai_scan()
    assert ("third", "impl") in flow._queue
    flow._stopping = True                                                               # 平台停止中不排
    flow._queue.clear(); flow._active.clear()
    stt.update(third, state="impl_failed", auto_retries=0)
    assert flow.ai_scan() == [] and not flow._queue


# 收件計劃與總覽：自動推進中的 ai 任務不算等你處理或失敗
def test_ai_pending_tasks_are_not_counted_as_needing_you(env):
    d = env.imp("pending_ai", ruling_mode="ai")
    stt.update(d, state="review_mismatch", review={"verdicts": []}, steps=[{"step": "review"}])
    env.flow.shutdown()
    env.start_flow(workers=False)
    row = env.flow.list()["tasks"][0]
    assert row["state"] == "ai_pending" and row["state_label"].startswith("AI 自動處理中")
    assert env.flow.status_snapshot()["tasks"][0]["state"] == "ai_pending"


# 7. 任何路徑最終都停在 frozen / freezable / skipped / eliminated 之一：
#    每次自動排隊都讓一個有上限的計數器加一，自動流程從不清零。對抗式隨機結果驗證。
@pytest.mark.parametrize("seed", range(40))
def test_any_path_terminates(tmp_path, seed):
    e = Env(tmp_path, ai_autopilot=True, ai_retry_backoff_s=[0])
    e.flow.shutdown()
    e.start_flow(workers=False)
    flow = e.flow
    d = e.imp("walk", ruling_mode="ai")
    rnd = random.Random(seed)
    stops = ["impl_blocked", "review_unclear", "review_mismatch", "review_failed", "impl_failed", "sheet_failed",
             "error", "engine_gap", "awaiting_ruling", "zero_trades", "freezable", "frozen", "skipped"]
    terminal = {"frozen", "freezable", "skipped", "eliminated"}
    stt.update(d, state=rnd.choice(stops[:9]), last_step="review", blocked_issues=["E1？"],
               review={"verdicts": [{"trade": "1", "verdict": "不符合", "reason": "x"}]})
    bound = fl.RULE_FILL_MAX_ROUNDS + fl.MISMATCH_REIMPL_MAX + fl.FAIL_RETRY_MAX
    enqueued = 0
    for _ in range(100):
        st = stt.read(d)
        if st["state"] in terminal:
            break
        with flow._cv:
            flow._ai_advance_locked(d)
        if flow._queue:
            _, step = flow._queue.popleft()
            flow._active.clear()
            enqueued += 1
            # 對抗式：這一步跑完落到任一停點（多半是又停住）
            stt.update(d, state=rnd.choice(stops[:10] if rnd.random() < .9 else stops), last_step=step)
    st = stt.read(d)
    assert st["state"] in terminal, st
    assert enqueued <= bound


# 8. 舊校驗收據倉位口徑與規則單不一致：AI 模式不等人工複審，自動在原區間重新校驗；用完重試預算淘汰
def test_sizing_hold_is_reverified_automatically(env, monkeypatch):
    d = env.imp("sizing_hold", ruling_mode="ai")
    monkeypatch.setattr(env.flow, "_ai_hold", lambda _d, _st: True)
    st = {"state": "review_mismatch", "ruling_mode": "ai", "auto_retries": 0, "state_note": "7 筆不符合規則單"}
    kind, step, fields, note = env.flow._ai_decide(d, st)
    assert (kind, step) == ("enqueue", "verify") and fields["_retry"] and "重新校驗" in note
    assert env.flow.ai_will_advance(st, d)
    kind, _, fields, note = env.flow._ai_decide(d, dict(st, auto_retries=fl.FAIL_RETRY_MAX))
    assert kind == "eliminate" and fields["state"] == "eliminated" and "倉位口徑" in note


# 9. 平台重啟造成的中斷：AI 模式自動從同一步接著跑，不扣預算
def test_interrupted_ai_task_resumes_same_step_without_budget(env):
    d = env.imp("interrupted_ai", ruling_mode="ai")
    st = {"state": "interrupted", "ruling_mode": "ai", "last_step": "impl", "auto_retries": 1}
    kind, step, fields, note = env.flow._ai_decide(d, st)
    assert (kind, step) == ("enqueue", "impl") and "_retry" not in fields and "繼續" in note
    assert env.flow._ai_decide(d, st, may_enqueue=False) is None
