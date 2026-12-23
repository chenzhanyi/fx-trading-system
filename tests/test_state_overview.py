"""Operator diagnostics use synthetic files only. No network or services."""
import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fx.diag import state_overview as diag
from fx.web import state_overview as web

NOW = datetime(2026, 12, 16, 9, tzinfo=timezone.utc)
AT = "2026-12-16T17:00:00+08:00"
HOST = "office"
PIPE = "sample-eur"
OLD_BAR = 1797411420 * 1_000_000_000
NEW_BAR = int(NOW.timestamp() - 60) * 1_000_000_000


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def lines(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")


def db_fixture(root, *, name=PIPE, state="current", time=NEW_BAR):
    path = root / name / "ledger.sqlite3"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("PRAGMA journal_mode=WAL; CREATE TABLE pipeline (id INTEGER, config TEXT, status TEXT);"
                         "CREATE TABLE bars(time INTEGER PRIMARY KEY, row TEXT);"
                         "CREATE TABLE ledger(kind TEXT, seq INTEGER, row TEXT)")
        cfg = {"id": name, "start": "2026-12-01T00:00:00Z", "symbol": "EURUSD"}
        db.execute("INSERT INTO pipeline VALUES (1, ?, ?)", (json.dumps(cfg), json.dumps({"state": state})))
        if time is not None:
            db.execute("INSERT INTO bars VALUES (?, '{}')", (time,))
    return path


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "sample"
    edge = path / "edge" / HOST
    put(edge / "pull_status.json", {"host": HOST, "state": "connected", "remote_last_seq": 30,
                                    "cursor_seq": 30, "last_contact": AT, "updated_at": AT})
    put(edge / "cursor.json", {"seq": 30, "updated_at": AT})
    put(edge / "shadow_apply.json", {"seq": 30, "read_seq": 30, "pending_groups": [], "updated_at": AT})
    put(path / "shadow" / "_edge.json", {PIPE: {"host": HOST, "phase": "edge", "since": AT}})
    db_fixture(path / "shadow")
    put(edge / "packages" / "state.json", {"workstation": HOST, "active_version": 2, "updated_at": AT})
    lines(path / "packages" / HOST / "pushes.jsonl", {"kind": "package", "version": 1},
          {"kind": "package", "version": 2}, {"kind": "real_arm"}, {"kind": "drill_book"})
    put(edge / "gateway" / "latest.json", {"workstation": HOST, "login": 1234, "at": AT,
        "send_state": "sending", "send_label": "可送單", "current": True, "ready": True,
        "positions": [{"type": 0}, {"type": 1}, {"type": 3}], "gate_reasons": [],
        "alerts": [{"msg": "已完成對帳", "at": "2026-12-16T12:00:00+08:00"}]})
    lines(edge / "gateway" / "events.jsonl", {"seq": 20, "received_at": AT, "at": "2026-12-16T15:00:00+08:00"})
    return path


def station(root):
    return diag.state_overview(root, now=NOW)["workstations"][0]


def test_normal_report_fields_and_utc(root):
    snapshot = diag.state_overview(root, now=NOW)
    assert snapshot["status"] == "normal" and snapshot["checked_at"] == "2026-12-16T09:00:00Z"
    host, = snapshot["workstations"]
    assert host["pull"]["lag"] == 0 and host["pull"]["last_contact"] == snapshot["checked_at"]
    assert host["pull"]["alarm"] is False
    assert host["shadow"]["applied_seq"] == 30 and host["shadow"]["pending_groups"] == []
    assert host["shadow"]["pipelines"][0]["latest_bar"] == "2026-12-16T08:59:00Z"
    assert host["packages"]["expected_version"] == host["packages"]["active_version"] == 2
    gw = host["gateway"]
    assert (gw["login"], gw["send_state"], gw["positions"], gw["pending_orders"]) == (1234, "sending", 2, 1)
    assert gw["alerts"] == [{"message": "已完成對帳", "at": "2026-12-16T04:00:00Z"}]
    assert gw["last_event_at"] == "2026-12-16T07:00:00Z"
    rendered = diag.format_report(snapshot)
    assert all(text in rendered for text in ("UTC", "正常", HOST, "30／30", "2／2", PIPE, "已完成對帳"))


def test_pull_and_apply_lags_pending_alarms_and_staggered_writes(root):
    base = root / "edge" / HOST
    put(base / "cursor.json", {"seq": 29})
    put(base / "pull_status.json", {"state": "connected", "remote_last_seq": 36, "cursor_seq": 28, "last_contact": AT})
    put(base / "shadow_apply.json", {"seq": 22, "read_seq": 29, "pending_groups": ["part"]})
    host = station(root)
    assert (host["pull"]["status"], host["pull"]["lag"]) == ("lagging", 7)
    assert (host["shadow"]["status"], host["shadow"]["lag"], host["shadow"]["pending_group_count"]) == ("lagging", 7, 1)
    assert host["shadow"]["pending_groups"] == ["part"] and host["shadow"]["cursor_seq"] == 29
    put(base / "cursor.json", {"seq": 38})
    assert station(root)["pull"]["status"] == "normal" and station(root)["pull"]["lag"] == 0
    put(base / "alarm.json", {"reason": "資料不符"})
    assert station(root)["pull"]["status"] == "error" and station(root)["pull"]["alarm"]
    put(base / "shadow_alarm.json", {PIPE: {"since": "2026-01-01T00:00:00Z"}})
    assert station(root)["shadow"]["pipelines"][0]["status"] == "normal"
    put(base / "shadow_alarm.json", {PIPE: {"since": AT}})
    assert station(root)["shadow"]["status"] == "error"


def test_stale_or_future_time_and_missing_event(root):
    base = root / "edge" / HOST
    pull_file = base / "pull_status.json"
    obj = json.loads(pull_file.read_text())
    obj["last_contact"] = "2026-12-16T08:50:00Z"
    put(pull_file, obj)
    gw_file = base / "gateway/latest.json"
    gw = json.loads(gw_file.read_text())
    gw["at"] = "2026-12-16T08:50:00Z"
    put(gw_file, gw)
    (base / "gateway/events.jsonl").unlink()
    host = station(root)
    assert host["pull"]["status"] == host["gateway"]["status"] == "lagging"
    assert host["gateway"]["last_event_at"] is None
    gw.update(at=AT, send_state="real_unarmed", send_label="真倉未開啟")
    put(gw_file, gw)
    assert station(root)["gateway"]["status"] == "normal"
    obj["last_contact"] = "2026-12-16T09:10:00Z"
    put(pull_file, obj)
    assert station(root)["pull"]["status"] == "error"


def test_partial_jsonl_keeps_last_complete_event_and_scrubs_free_text(root):
    edge = root / "edge" / HOST
    events = edge / "gateway/events.jsonl"
    with events.open("a") as stream:
        stream.write('{"at":')
    gw_file = edge / "gateway/latest.json"
    gw = json.loads(gw_file.read_text())
    gw.update(send_state="dry", ready=False, gate_reasons=["風險超限", "無法開啟 /private/example/path"],
              alerts=[{"msg": "無法開啟 C:\\private\\example", "at": AT}], extra_account="hide-this-field")
    put(gw_file, gw)
    put(edge / "pull_status.json", {"state": "backoff", "last_error": "Bearer never-expose-this-fixture",
                                    "remote_last_seq": 30, "last_contact": AT})
    host = station(root)
    text = json.dumps(host, ensure_ascii=False)
    assert all(value not in text for value in ("never-expose", "/private", "C:", "hide-this-field"))
    assert host["gateway"]["last_event_at"] == "2026-12-16T07:00:00Z"
    assert host["gateway"]["status"] == "error" and "風險超限" in host["gateway"]["gate_reasons"]
    assert host["pull"]["last_error"] == diag.HIDDEN
    events.write_bytes(b"broken record\n")
    assert station(root)["gateway"]["status"] == "error"


def test_live_cursor_ahead_of_last_heartbeat_by_one_is_caught_up(root):
    base = root / "edge" / HOST
    put(base / "cursor.json", {"seq": 39145, "updated_at": AT})
    put(base / "pull_status.json", {"host": HOST, "state": "connected", "cursor_seq": 39144,
                                    "remote_last_seq": 39144, "last_contact": AT, "last_error": None})
    pull = station(root)["pull"]
    assert (pull["status"], pull["lag"], pull["cursor_seq"], pull["remote_last_seq"]) == ("normal", 0, 39145, 39144)


@pytest.mark.parametrize("case, expected", [
    ("staging", "normal"), ("active", "normal"), ("pending", "lagging"), ("superseded", "normal"),
    ("wrong-push", "error"), ("wrong-accepted", "error"), ("wrong-reject", "error"), ("no-event", "error"),
    ("signature", "error"), ("wrong-host", "error"), ("other-alert", "error"), ("wrong-time", "error"),
])
def test_package_retransmission_requires_matching_push_and_workstation_evidence(root, case, expected):
    base = root / "edge" / HOST / "packages"
    sha, other = "a" * 64, "b" * 64
    reasons = ["版本 11 不大於本機已收過的最大版本 11（退回後要重新核准成新版本）"]
    if case == "active":
        reasons.insert(0, "prev_version=10 不等於本機目前生效版本 11")
    else:
        reasons.insert(0, "版本 11 正在生效中，等它全部生效（active）後再送")
    if case in ("signature", "superseded"):
        reasons.append("策略包簽名不符")
    active = 10 if case == "pending" else 12 if case == "superseded" else 11
    put(base / "state.json", {"workstation": HOST, "active_version": active, "accepted_max": max(active, 11),
                              "staged_version": 11 if case == "pending" else None,
                              "rejected": {"11": {"at": AT, "reasons": reasons}},
                              "alerts": ["目標不符"] if case == "other-alert" else []})
    push = {"kind": "package", "workstation": HOST, "version": 11, "package_sha256": sha}
    # 第 12 版已生效，後來即使又重送舊 11 版也不影響目前版本。
    previous = 12 if case == "superseded" else 10
    lines(root / "packages" / HOST / "pushes.jsonl", {**push, "version": previous, "package_sha256": other},
          {**push, "package_sha256": other if case == "wrong-push" else sha})
    event = {"v": 1, "workstation": HOST, "version": 11, "at": AT, "package_sha256": sha, "reasons": []}
    if case != "no-event":
        accepted = {**event, "seq": 20, "event": "active" if case == "active" else "staged",
                    "package_sha256": other if case == "wrong-accepted" else sha}
        refused = {**event, "seq": 21, "event": "rejected", "reasons": reasons,
                   "workstation": "another" if case == "wrong-host" else HOST,
                   "at": "2026-12-16T00:00:00Z" if case == "wrong-time" else AT,
                   "package_sha256": other if case == "wrong-reject" else sha}
        events = [accepted, refused]
        if case == "staging":
            events.append({**event, "seq": 22, "event": "active"})
        lines(base / "events.jsonl", *events)
    pkg = station(root)["packages"]
    assert pkg["status"] == expected
    assert pkg["expected_version"] == (11 if case in ("active", "staging", "pending", "other-alert") else previous)


def test_current_package_signature_failure_after_rollback_is_not_historical(root):
    lines(root / "packages" / HOST / "pushes.jsonl",
          {"kind": "package", "version": 10}, {"kind": "package", "version": 11},
          {"kind": "control", "action": "rollback", "from": 11, "to": 10},
          {"kind": "package", "version": 10})
    put(root / "edge" / HOST / "packages/state.json",
        {"active_version": 10, "accepted_max": 11, "staged_version": None,
         "rejected": {"10": {"at": AT, "reasons": ["簽名不符"]}}})
    pkg = station(root)["packages"]
    assert pkg["expected_version"] == pkg["active_version"] == 10
    assert pkg["status"] == "error"


def test_rollback_rejected_packages_and_absent_push_history(root):
    pushes = root / "packages" / HOST / "pushes.jsonl"
    state = root / "edge" / HOST / "packages/state.json"
    lines(pushes, {"kind": "package", "version": 1}, {"kind": "package", "version": 2},
          {"kind": "control", "from": 2, "to": 1}, {"kind": "real_arm"}, {"kind": "drill_book"})
    assert station(root)["packages"]["expected_version"] == 1
    assert station(root)["packages"]["status"] == "lagging"
    put(state, {"active_version": 1})
    assert station(root)["packages"]["status"] == "normal"
    lines(pushes, {"kind": "package", "version": 1}, {"kind": "package", "version": 3})
    put(state, {"active_version": 1, "rejected": {"3": {"reasons": ["無法核對"]}}})
    assert station(root)["packages"]["expected_version"] == 1
    assert station(root)["packages"]["status"] == "error"
    pushes.unlink()
    put(state, {"active_version": 1})
    assert station(root)["packages"]["expected_version"] is None and station(root)["packages"]["status"] == "lagging"


def test_all_hosts_partial_files_and_invalid_location(root, tmp_path):
    (root / "edge" / "remote").mkdir()
    (root / "edge" / "remote/pull_status.json").write_text("[")
    (root / "packages" / "desk-only").mkdir()
    outside = tmp_path / "unrelated"
    put(outside / "pull_status.json", {"state": "connected", "last_error": "outside-fixture"})
    (root / "edge" / "linked").symlink_to(outside, target_is_directory=True)
    db_fixture(root / "shadow", name="elsewhere")
    db_fixture(root / "shadow", name="native")
    put(root / "shadow/_assignments.json", {"elsewhere": "legacy", PIPE: "unused"})
    snap = diag.state_overview(root, now=NOW, configured_hosts=["registered", "linked"])
    rows = {row["id"]: row for row in snap["workstations"]}
    assert set(rows) == {HOST, "remote", "desk-only", "registered", "linked", "local", "legacy"}
    assert rows["office"]["status"] == "normal" and rows["remote"]["pull"]["status"] == "error"
    assert rows["desk-only"]["pull"]["status"] == rows["registered"]["pull"]["status"] == "lagging"
    assert rows["linked"]["pull"]["status"] == "error" and "outside-fixture" not in json.dumps(rows)
    assert rows["legacy"]["shadow"]["pipelines"][0]["id"] == "elsewhere"
    assert rows["local"]["shadow"]["pipelines"][0]["id"] == "native"
    assert "pull" not in rows["legacy"]
    bad = tmp_path / "empty"
    assert diag.state_overview(bad, now=NOW)["workstations"] == []
    assert not bad.exists()


def test_identity_mismatch_never_displays_another_stations_account(root):
    base = root / "edge" / HOST
    put(base / "gateway/latest.json", {"workstation": "other", "login": 98765432})
    put(base / "pull_status.json", {"host": "other", "state": "connected"})
    put(base / "packages/state.json", {"workstation": "other", "active_version": 9})
    host = station(root)
    assert all(host[k]["status"] == "error" for k in ("pull", "packages", "gateway"))
    assert host["gateway"]["login"] is None and host["packages"]["active_version"] is None
    assert "98765432" not in json.dumps(host)


def test_live_wal_latest_bar_without_writing_source(root):
    dbfile = root / "shadow" / PIPE / "ledger.sqlite3"
    with closing(sqlite3.connect(dbfile)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO bars VALUES (?, '{}')", (NEW_BAR + 60 * 10**9,))
        writer.commit()
        def signatures():
            return [(p.name, p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(dbfile.parent.iterdir())]
        before = signatures()
        assert any(name.endswith("-wal") and raw for name, _, raw in before)
        assert station(root)["shadow"]["pipelines"][0]["latest_bar"] == "2026-12-16T09:00:00Z"
        assert signatures() == before


@pytest.mark.parametrize(("state", "status"), [("closed", "normal"), ("gap", "lagging"), ("error", "error"), ({}, "error")])
def test_shadow_market_states_and_malformed_data(root, state, status):
    dbfile = root / "shadow" / PIPE / "ledger.sqlite3"
    with closing(sqlite3.connect(dbfile)) as db, db:
        db.execute("UPDATE pipeline SET status=?", (json.dumps({"state": state}),))
    row = station(root)["shadow"]["pipelines"][0]
    assert row["status"] == status and row["latest_bar"] == "2026-12-16T08:59:00Z"


def test_parallel_shows_mac_and_workstation_comparison(root):
    put(root / "shadow/_edge.json", {PIPE: {"host": HOST, "phase": "parallel", "since": AT}})
    db_fixture(root / "edge" / HOST / "shadow", time=OLD_BAR)
    row = station(root)["shadow"]
    assert row["status"] == "lagging"
    assert row["pipelines"][0]["latest_bar"] != row["pipelines"][0]["parallel_bar"]
    assert "本機正式帳本" in dict(diag.details("shadow", row))[PIPE]


def test_web_and_command_read_only_selected_root(root, monkeypatch, capsys):
    from fx.data import config
    monkeypatch.setattr(config, "settings", lambda: {})
    monkeypatch.setattr(config, "data_dir", lambda: pytest.fail("explicit root ignored"))
    parser = argparse.ArgumentParser()
    diag.add_args(parser)
    for output_json in (True, False):
        args = parser.parse_args(["state", "--data-dir", str(root)] + (["--json"] if output_json else []))
        args.func(args)
        out = capsys.readouterr().out
        if output_json:
            assert json.loads(out)["workstations"][0]["gateway"]["login"] == 1234
        else:
            assert HOST in out and "持倉／掛單" in out
    response = web.overview(SimpleNamespace(app=SimpleNamespace(data_dir=root)))
    assert len(response["workstations"][0]["sections"]) == 4


def test_frontend_refreshes_with_read_only_get_and_keeps_report_on_failure():
    from m6_dom import run_dom
    run_dom("common.js", "state_overview.js", code=r"""
const root = document.createElement("section"); root.id = "state-overview";
document.body.append(root);
document.getElementById = id => id === root.id ? root : null;
let reads = 0;
FX.get = async (path, options) => {
  assert.equal(path, "/api/diag/state"); assert.equal(options.token, true);
  if (++reads === 2) throw new Error("unavailable");
  return {checked_at: "2026-12-16T09:00:00Z", workstations: [{id: "office", status: "normal",
    reason:"已追平", sections:[{label:"下單網關", status:"normal", reason:"帳戶摘要已更新",
    details:[["帳號","1234"], ["閘門原因","<img onerror=fixture>"]]}]}]};
};
await loadStateOverview();
assert.ok(root.textContent.includes("1234")); assert.ok(root.textContent.includes("office"));
assert.ok(root.textContent.includes("UTC")); assert.ok(!root.querySelector("img"));
assert.ok(root.textContent.includes("2026-12-16 09:00:00"));
const button = root.querySelector("button");
assert.equal(button.disabled, false);
button.click(); await new Promise(setImmediate);
assert.equal(reads, 2); assert.ok(root.textContent.includes("上次讀取")); assert.ok(root.textContent.includes("1234"));
assert.equal(button.disabled, false);
""")


def test_intentional_pull_pause_is_visible_without_claiming_current_tip_or_masking_alarm(root):
    base = root / "edge" / HOST
    put(base / "pull_status.json", {"state": "drill_paused", "remote_last_seq": 30, "last_contact": AT})
    view = station(root)["pull"]
    assert view["status"] == "lagging" and "斷網演練" in view["reason"]
    assert view["lag"] is None and view["remote_last_seq"] is None
    put(base / "alarm.json", {"seq": 29})
    assert station(root)["pull"]["status"] == "error"


def test_market_only_reports_the_missing_terminal_without_requiring_trading(tmp_path):
    host = "windows-mt4"
    edge = tmp_path / "edge" / host
    cfg = {host: {"market_only": True}}
    report = {"host": host, "state": "connected", "last_contact": AT, "cursor_seq": 0, "remote_last_seq": 0,
              "market": "mt4_stopped", "market_at": AT, "assisted": True}

    def read(**changes):
        put(edge / "pull_status.json", {**report, **changes})
        return diag.state_overview(tmp_path, now=NOW, configured_hosts=cfg)["workstations"][0]

    row = read()
    assert row["status"] == "lagging" and "MT4 未啟動" in row["reason"]
    assert not set(row) & {"gateway", "packages", "shadow"}
    assert row["pull"]["cursor_seq"] == row["pull"]["lag"] == 0 and not (edge / "cursor.json").exists()
    assert "主控代啟" in str(diag.details("pull", row["pull"]))
    receiver = read(market="receiver_stopped")
    assert receiver["status"] == "error" and "接收器未回報" in receiver["reason"]
    assert read(market_at=None)["reason"] == "等待接收器回報"
    assert read(market="listening", remote_last_seq=1)["pull"]["cursor_seq"] is None
    put(edge / "gateway" / "latest.json", {"workstation": "wrong"})
    assert read()["gateway"]["status"] == "error"
