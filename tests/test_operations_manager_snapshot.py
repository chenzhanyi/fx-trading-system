import json

from fx.bridge.livestore import source_id
from fx.operations import manager_snapshot


def _bridge_state(root, *, source=None):
    path = root / "bridge-status.json"
    path.write_text(json.dumps({
        "updated_at": "2026-11-20T12:00:00Z",
        "running": True,
        "config": {"stale_after_s": 90},
        "sources": source or {},
    }), encoding="utf-8")
    return path


def test_authenticated_fresh_connected_heartbeat_marks_relay_ready(tmp_path, monkeypatch):
    now = manager_snapshot.datetime.now(manager_snapshot.timezone.utc).timestamp()
    seen = manager_snapshot.datetime.fromtimestamp(now - 10, manager_snapshot.timezone.utc).isoformat()
    sid = source_id("FXCM-USDDemo02", "home-terminal")
    state = _bridge_state(tmp_path, source={sid: {
        "last_heartbeat": seen, "connected": True, "server": "FXCM-USDDemo02", "instance": "home-terminal"}})
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: {
        "bridge": {"state_file": str(state), "source_workstations": {sid: "windows-mt4"}}})
    rows = [{"id": "relay-demo", "state": "running", "pid": 123,
             "detail": "轉接監控運行中；遠端尚未確認"}]

    receipts = manager_snapshot._attach_success_receipts(tmp_path, rows, {})

    assert rows[0]["state"] == "ready"
    assert "FXCM-USDDemo02 已連線" in rows[0]["detail"]
    assert rows[0]["heartbeat_state"] == "fresh_connected"
    assert rows[0]["last_success_utc"] == seen
    assert sid in receipts["sources"]


def test_stale_offline_and_stopped_relays_are_not_reported_ready(tmp_path, monkeypatch):
    now = manager_snapshot.datetime.now(manager_snapshot.timezone.utc).timestamp()
    stale = manager_snapshot.datetime.fromtimestamp(now - 300, manager_snapshot.timezone.utc).isoformat()
    fresh = manager_snapshot.datetime.fromtimestamp(now - 5, manager_snapshot.timezone.utc).isoformat()
    demo = source_id("FXCM-USDDemo02", "home-terminal")
    office = source_id("FXCM-USDReal03", "office-terminal")
    state = _bridge_state(tmp_path, source={
        demo: {"last_heartbeat": stale, "last_seen": fresh, "connected": True,
               "instance": "home-terminal", "server": "FXCM-USDDemo02"},
        office: {"last_heartbeat": fresh, "connected": False,
                 "instance": "office-terminal", "server": "FXCM-USDReal03"},
    })
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: {
        "bridge": {"state_file": str(state), "source_workstations": {demo: "windows-mt4", office: "windows-office"}}})
    monkeypatch.setattr(manager_snapshot, "_all_markets_closed", lambda _now: False)   # 開市中：逾時才算 stale
    rows = [
        {"id": "relay-demo", "state": "running", "pid": 123},
        {"id": "relay-office", "state": "running", "pid": 456},
        {"id": "relay-office", "state": "stopped", "pid": None},
        {"id": "relay-demo", "state": "running", "pid": 789},
    ]
    # The last demo row uses a missing source fixture to verify offline handling.
    _attach = manager_snapshot._attach_success_receipts
    _attach(tmp_path, rows[:3], {})
    state.write_text(json.dumps({"running": True, "config": {"stale_after_s": 90},
                                 "sources": {"fxcm-usdreal03": {"last_seen": fresh,
                                                                   "connected": False}}}), encoding="utf-8")
    _attach(tmp_path, rows[3:], {})

    assert rows[0]["state"] == "stale"
    assert rows[1]["state"] == "degraded" and "connected=false" in rows[1]["error_summary"]
    assert rows[2]["state"] == "stopped"
    assert rows[3]["state"] == "unknown"


def test_shared_broker_heartbeat_never_confirms_home_relay(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    fresh = now.isoformat()
    office = source_id("FXCM-USDDemo02", "office-terminal")
    status = _bridge_state(tmp_path, source={
        "fxcm-usddemo02": {"server": "FXCM-USDDemo02", "last_heartbeat": fresh, "last_seen": fresh, "connected": True},
        office: {"server": "FXCM-USDDemo02", "instance": "office-terminal", "last_heartbeat": fresh, "connected": True},
    })
    monkeypatch.setattr(manager_snapshot, "system_settings", lambda: {"bridge": {
        "state_file": str(status), "source_workstations": {"fxcm-usddemo02": "windows-mt4", office: "windows-office"}}})
    for probe, checked, expected in [("offline", fresh, "offline"), ("ready", fresh, "unknown"),
                                      ("offline", (now - timedelta(minutes=10)).isoformat(), "unknown")]:
        rows = [{"id": "relay-demo", "state": "running", "pid": 123},
                {"id": "research", "state": "ready", "workstation_probes": {
                    "windows-mt4": {"state": probe, "last_checked": checked}}}]
        receipts = manager_snapshot._attach_success_receipts(tmp_path, rows, {})
        assert receipts["sources"]["fxcm-usddemo02"]["last_heartbeat"] == fresh
        assert receipts["sources"]["fxcm-usddemo02"]["connected"] is True
        assert rows[0]["state"] == expected and rows[0]["last_success_utc"] is None
        assert "windows-mt4" in rows[0]["detail"]


def test_overall_is_recomputed_from_enriched_relay_states():
    snapshot = {"overall": "degraded", "dependencies": [], "services": [
        {"id": "relay-demo", "state": "ready"}, {"id": "bridge", "state": "ready"}]}
    manager_snapshot._recalculate_overall(snapshot)
    assert snapshot["overall"] == "ready"

    snapshot["services"][0]["state"] = "stale"
    manager_snapshot._recalculate_overall(snapshot)
    assert snapshot["overall"] == "degraded"


def test_digest_uses_worst_cot_child_and_localized_levels(tmp_path):
    raw = {"overall": "ready", "services": [
        {"id": "cot-poll", "name": "COT poll", "state": "ready"},
        {"id": "shadow", "name": "shadow", "state": "running", "pending_reason": "等待點差資料"}],
        "cot_report": {"poll": {"state": "success"},
                       "sync": {"state": "error", "error_summary": "sync down"}},
        "pull": {"state": "idle"}, "batches": {"batches": []}}

    view = manager_snapshot.present_snapshot(raw, root=tmp_path)

    assert view["manager_digest"]["level"] == "failure"
    assert view["manager_digest"]["label"] == "故障"
    assert view["manager_digest"]["color"] == "red"
    assert view["services"][1]["status_label"] == "等待中"
    assert view["manager_digest"]["cot"]["detail"] == "家裡持倉同步執行失敗，請檢查狀態回執"


def test_pull_digest_keeps_source_empty_note_count_and_partial_error(tmp_path):
    raw = {"services": [], "cot_report": {}, "batches": {"batches": []},
           "pull": {"state": "success", "finished_at_utc": "2026-11-20T10:00:00Z", "steps": [
               {"id": "fxcm_demo02", "state": "fresh", "result": {"state": "fresh", "source_empty_gaps": [{"minutes": 1}] * 40}},
               {"id": "fxcm_real03", "state": "closed", "result": {"state": "closed", "source_empty_gaps": [{"minutes": 1}] * 40}}]}}
    view = manager_snapshot.present_snapshot(raw, root=tmp_path)
    assert view["manager_digest"]["pull"]["detail"].count("分鐘券商無報價，已記錄") == 2
    assert view["manager_digest"]["pull"]["finished_at_utc"] == "2026-11-20T10:00:00Z"

    raw["pull"] = {"state": "partial", "error_summary": "receiver partial", "steps": [
        {"id": "fxcm_demo02", "state": "partial", "error_summary": "gap remains"}]}
    view = manager_snapshot.present_snapshot(raw, root=tmp_path)
    assert view["manager_digest"]["pull"]["detail"] == "行情補數尚未完整，請檢查來源回執"
    assert view["manager_digest"]["pull"]["level"] == "attention"


def test_overdue_cot_and_main_batch_pause_reason_are_visible(tmp_path):
    state = tmp_path / ".cache/main-batch-coordinator"
    state.mkdir(parents=True)
    (state / "checkpoint.json").write_text(json.dumps({"active_batch": {
        "number": 1, "paused_reason": "quota_unknown_or_below_25_percent_reserve"}}), encoding="utf-8")
    raw = {"services": [{"id": "cot-poll", "state": "ready"}],
           "cot_report": {"schedule": {"alert": {"state": "overdue", "expected_report_date": "2026-11-13"}}},
           "pull": {"state": "idle"}, "batches": {"batches": [{"id": "main:001", "state": "paused"}]}}

    view = manager_snapshot.present_snapshot(raw, root=tmp_path)
    assert view["services"][0]["status_label"] == "注意"
    assert "2026-11-13" in view["manager_digest"]["cot"]["detail"]
    assert "等待 Codex 額度" in view["batches"]["batches"][0]["status_detail"]


def test_persisted_pull_receipt_normalizes_empty_gaps_and_keeps_sync_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_snapshot, "_age_s", lambda *a, **k: 3600.0)   # 固定「剛拉完」，不隨日曆走舊
    raw = {"services": [{"id": "cot-poll", "name": "CFTC 持倉報告同步", "state": "ready"},
                         {"id": "cot-sync", "name": "COT 同步至 windows-mt4", "state": "ready"}],
           "cot_report": {"poll": {"state": "success"},
                          "sync": {"state": "error", "error_summary": "home sync failed"}},
           "batches": {"batches": []}, "pull": {"state": "completed_with_errors",
             "finished_at_utc": "2026-11-20T10:45:48Z", "steps": [
                 {"id": "fxcm_demo02", "state": "partial", "finished_at_utc": "2026-11-20T10:45:09Z",
                  "error_summary": "receiver 記錄有交易時段分鐘無來源報價；未建立 EA 補缺請求",
                  "result": {"state": "partial", "error_summary": "receiver 記錄有交易時段分鐘無來源報價",
                             "source_empty_gaps": [{"minutes": 5}, {"minutes": 35}]}},
                 {"id": "home_sync", "state": "success", "finished_at_utc": "2026-11-20T10:45:48Z",
                  "result": {"state": "error", "error_summary": "home sync failed"}}]}}

    view = manager_snapshot.present_snapshot(raw, root=tmp_path)
    digest = view["manager_digest"]
    assert digest["level"] == "failure"
    assert digest["pull"]["level"] == "failure"
    assert "Demo02：40 分鐘券商無報價，已記錄" in digest["pull"]["detail"]
    assert digest["pull"]["completion_label"] == "上次拉取：11/20 18:45 失敗"
    assert digest["cot"]["level"] == "failure"
    # 2026-11-22 起 cot-poll 只反映官方來源與排期：家裡同步失敗不再讓它顯示故障（本例官方排期資料缺 ⟹ 注意）
    assert next(row for row in digest["services"] if row["id"] == "cot-poll")["status_level"] == "attention"
    assert next(row for row in digest["services"] if row["id"] == "cot-sync")["status_level"] == "failure"


def test_only_confirmed_fresh_closed_pull_steps_count_as_completed():
    pull = {"steps": [
        {"id": "fxcm_demo02", "state": "fresh", "result": {"state": "fresh"}},
        {"id": "fxcm_real03", "state": "closed", "result": {"state": "closed"}},
        {"id": "fxcm_demo02", "state": "fresh", "result": {"state": "fresh", "stale_symbols": ["EURUSD"]}},
        {"id": "fxcm_real03", "state": "closed", "result": {"state": "closed", "unresolved_targets": ["XAUUSD"]}},
    ]}
    rows = manager_snapshot._pull_steps(pull)
    assert [row["outcome"] for row in rows] == ["completed", "completed", "partial", "partial"]
    assert rows[2]["detail"] == "仍有 1 個商品資料過期"
    assert rows[3]["detail"] == "仍有 1 個目標未完成"


def test_live_shaped_completed_with_errors_empty_quote_cycle_is_normal(tmp_path):
    from datetime import datetime, timezone, timedelta
    finish = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    next_release = datetime.now(timezone.utc) + timedelta(days=1)
    raw = {"services": [], "cot_report": {"poll": {"state": "success"}, "sync": {"state": "success"},
            "latest_verified_release": {"report_date": "2026-11-10"},
            "schedule": {"state": "current", "alert": {"state": "not_due"}, "events": [{
                "scheduled_instant_utc": next_release.isoformat().replace("+00:00", "Z"),
                "scheduled_release_date": next_release.date().isoformat()}]}}, "batches": {"batches": []},
           "pull": {"state": "completed_with_errors", "finished_at_utc": finish, "steps": [
               {"id": "fxcm_demo02", "state": "partial", "finished_at_utc": finish,
                "error_summary": "receiver 記錄有交易時段分鐘無來源報價；未建立 EA 補缺請求",
                "result": {"state": "partial", "source_empty_gaps": [{"minutes": 40}]}},
               {"id": "fxcm_real03", "state": "partial", "finished_at_utc": finish,
                "error_summary": "receiver 記錄有交易時段分鐘無來源報價；未建立 EA 補缺請求",
                "result": {"state": "partial", "source_empty_gaps": [{"minutes": 40}]}},
               {"id": "cot_poll", "state": "success", "finished_at_utc": finish,
                "result": {"state": "success"}},
               {"id": "home_sync", "state": "success", "finished_at_utc": finish,
                "result": {"state": "success"}}]}}
    view = manager_snapshot.present_snapshot(raw, root=tmp_path)
    pull = view["manager_digest"]["pull"]
    assert view["overall_level"] == "normal"
    assert pull["level"] == "normal"
    assert [step["outcome"] for step in pull["steps"]] == ["completed"] * 4
    assert "40 分鐘券商無報價，已記錄" in pull["detail"]
    assert pull["completion_label"].endswith("完成")


def test_parent_cot_process_and_interrupted_cycle_override_cached_success(tmp_path):
    raw = {"services": [{"id": "cot-poll", "state": "failed", "detail": "daemon error"},
                         {"id": "cot-sync", "state": "ready"}],
           "cot_report": {"poll": {"state": "success"}, "sync": {"state": "success"},
                          "latest_verified_release": {"report_date": "2026-11-10"},
                          "schedule": {"state": "current", "alert": {"state": "not_due"},
                                       "events": [{"scheduled_instant_utc": "2026-11-21T20:30:00Z",
                                                   "scheduled_release_date": "2026-11-21"}]}},
           "batches": {"batches": []}, "pull": {"state": "interrupted", "error_summary": "cycle stopped",
             "steps": [{"id": "fxcm_demo02", "state": "fresh", "result": {"state": "fresh"}},
                       {"id": "fxcm_real03", "state": "closed", "result": {"state": "closed"}},
                       {"id": "cot_poll", "state": "success", "result": {"state": "success"}},
                       {"id": "home_sync", "state": "success", "result": {"state": "success"}}]}}
    view = manager_snapshot.present_snapshot(raw, root=tmp_path)
    assert view["manager_digest"]["cot"]["level"] == "failure"
    assert next(row for row in view["manager_digest"]["services"] if row["id"] == "cot-poll")["status_level"] == "failure"
    assert view["manager_digest"]["pull"]["level"] == "failure"


def test_cot_detail_uses_worst_sync_failure_over_poll_partial():
    raw = {"services": [{"id": "cot-poll", "state": "ready"}, {"id": "cot-sync", "state": "ready"}],
           "cot_report": {"poll": {"state": "partial", "error_summary": "partial poll"},
                          "sync": {"state": "error", "error_summary": "sync daemon failed"},
                          "latest_verified_release": {"report_date": "2026-11-10"},
                          "schedule": {"state": "current", "alert": {"state": "not_due"},
                                       "events": [{"scheduled_instant_utc": "2026-11-21T20:30:00Z",
                                                   "scheduled_release_date": "2026-11-21"}]}},
           "batches": {"batches": []}, "pull": {"state": "idle"}}
    view = manager_snapshot.present_snapshot(raw, root="/tmp/fx-cot-digest-test")
    assert view["manager_digest"]["cot"]["level"] == "failure"
    assert view["manager_digest"]["cot"]["detail"] == "家裡持倉同步執行失敗，請檢查狀態回執"
    assert next(row for row in view["services"] if row["id"] == "cot-sync")["status_level"] == "failure"


def test_bridge_offline_and_mixed_source_gap_stale_result_are_not_successful():
    rows = manager_snapshot._pull_steps({"steps": [
        {"id": "fxcm_demo02", "state": "offline", "result": {"state": "offline"}},
        {"id": "fxcm_real03", "state": "partial", "result": {"state": "partial",
            "source_empty_gaps": [{"minutes": 40}], "stale_symbols": ["EURUSD"]}}]})
    assert rows[0]["outcome"] == "failed"
    assert rows[1]["outcome"] == "partial"
    assert "40 分鐘券商無報價" not in rows[1]["detail"]
    assert "商品資料過期" in rows[1]["detail"]


def test_next_release_does_not_reuse_past_alert_or_stale_schedule_event():
    raw = {"services": [], "cot_report": {"poll": {"state": "success"}, "sync": {"state": "success"},
            "latest_verified_release": {"report_date": "2026-11-10"},
            "schedule": {"state": "stale", "alert": {"state": "overdue",
                "expected_report_date": "2026-11-03", "scheduled_event": {
                    "scheduled_instant_utc": "2026-11-01T20:30:00Z"}},
                "events": [{"scheduled_instant_utc": "2026-11-01T20:30:00Z",
                            "scheduled_release_date": "2026-11-01"}]}},
           "pull": {"state": "idle"}, "batches": {"batches": []}}
    cot = manager_snapshot.present_snapshot(raw, root="/tmp/fx-stale-schedule-test")["manager_digest"]["cot"]
    assert cot["next_release_date"] is None
    assert cot["expected_release_at_sg"] is None
    assert cot["alert_expected_report_date"] == "2026-11-03"
    assert cot["schedule_time_state"] == "missing"


def test_snapshot_passes_self_ready_only_when_serving_console(monkeypatch):
    import importlib.util as ilu
    from fx.operations import manager_snapshot as ms
    seen = []
    real_exec = None

    class FakeSM:
        @staticmethod
        def service_specs(project): return {"console": ("分析控制台", [], 8801)}
        @staticmethod
        def _status_result(selected, specs, root, assume_ready=()):
            seen.append(tuple(assume_ready))
            return {"services": [], "dependencies": []}

    class Loader:
        def exec_module(self, module): module.__dict__.update(FakeSM.__dict__)
    monkeypatch.setattr(ilu, "spec_from_file_location", lambda *a, **k: type("S", (), {"loader": Loader()})())
    monkeypatch.setattr(ilu, "module_from_spec", lambda spec: type("M", (), {})())
    ms.operations_snapshot(serving_console=True)
    ms.operations_snapshot()
    assert seen == [("console",), ()]


def test_edge_pull_office_rows_keep_their_own_text_and_levels():
    raw = {"services": [{"id": "edge-pull-office", "state": "ready", "detail": "與工作站連線正常"}],
           "batches": {"batches": []}, "pull": {"state": "idle"}}
    row = next(r for r in manager_snapshot.present_snapshot(raw, root="/tmp/fx-edge-pull-test")["services"]
               if r["id"] == "edge-pull-office")
    assert row["status_level"] == "normal" and row["status_detail"] == "工作站行情回傳正常"
    raw["services"] = [{"id": "edge-pull-office", "state": "waiting", "detail": "工作站暫時連不上，交易不受影響"}]
    row = next(r for r in manager_snapshot.present_snapshot(raw, root="/tmp/fx-edge-pull-test")["services"]
               if r["id"] == "edge-pull-office")
    assert row["status_level"] == "waiting" and row["status_detail"] == "工作站暫時連不上，交易不受影響"
    raw["services"] = [{"id": "edge-pull-office", "state": "error", "detail": "拉取已停止：鏈接不上"}]
    row = next(r for r in manager_snapshot.present_snapshot(raw, root="/tmp/fx-edge-pull-test")["services"]
               if r["id"] == "edge-pull-office")
    assert row["status_level"] == "failure" and "拉取已停止" in row["status_detail"]
