"""Exercise real scans, source capture, queue admission and the HTTP owner using an offline Codex stub."""
import json
import threading
import time
import zipfile
from xml.sax.saxutils import escape

import pytest

from fx.genflow import endpoint, state
from fx.genflow.flow import FlowError
from fx.genflow.source_capture import prepared_archive_text
from fx.inbox import repair_codex, scan
from fx.inbox.ingest import SourceArchive
from fx.inbox.plan import PlanError
from fx.inbox.service import Inbox
from test_genflow import _req
from test_genflow_service import console, owner, post, sample, wait_for
from test_inbox_ingest import _flow, _packet_text
from test_inbox_structure import _bundle

REPLY = '{"apply":[1]}'
SPLIT = '收盘确认后检查 |Close - Open| < 2（E001）。'


def damaged(**kwargs):
    return _packet_text(**kwargs).replace("只在收盘后判断。", SPLIT)


def wait_idle(box):
    wait_for(lambda: not (box.repairs.snapshot()["queued"] or box.repairs.snapshot()["running"]))
    return box.list()


@pytest.fixture
def example(tmp_path, monkeypatch):
    def forbid(*_args):
        pytest.fail("unexpected provider call")

    monkeypatch.setattr(repair_codex, "run_codex", forbid)
    directory = tmp_path / "收件"
    directory.mkdir()
    flow = _flow(tmp_path)
    box = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    try:
        yield box
    finally:
        box.shutdown()
        flow.shutdown()


def seed(box, content=None):
    source = box.directory / "sample.md"
    source.write_text(content or damaged())
    listing = box.rescan()
    return source, listing["ideas"][0]["repair"]["id"]


def test_packet_to_ready_and_archived_regeneration_preserve_identity_and_pipes(example, monkeypatch, tmp_path):
    box = example
    monkeypatch.setattr(repair_codex, "run_codex", lambda *a: REPLY)
    source, token = seed(box)
    raw = source.read_bytes()
    before = box._index["ideas"][0]
    box.mark([before["key"]], "todo")
    assert box.detail(before["key"])["repair"]["id"] == token
    assert not before["generation_eligible"]
    result = box.repairs.enqueue([token, token])
    assert (result["accepted"], result["skipped"]) == (1, 1)
    view = wait_idle(box)
    assert view["repairs"]["last"]["state"] == "done", view["repairs"]
    assert view["counts"]["files"] == view["counts"]["ideas"] == 1
    assert not box.plan.status()["plan"] and not list(state.list_dirs(box.flow.root))
    ready = view["ideas"][0]
    assert ready["sampling_eligible"] and ready["mark"] == "todo"
    assert ready["key"] == before["key"] and ready["repaired"] and not ready["review_reason"]
    assert source.read_bytes() == raw
    assert box.rescan()["ideas"][0]["sampling_eligible"]
    fresh = scan.scan([box.directory])
    assert fresh["ideas"] == box._index["ideas"]
    row = fresh["ideas"][0]
    ref = {"key": row["key"], "fingerprint": row["fingerprint"]}
    formula = r"\|Close - Open\|"
    assert formula in box.detail(row["key"])["preview"]
    assert formula in box.resolve_source(ref)["text"]
    with pytest.raises(PlanError):
        box.resolve_source({**ref, "fingerprint": before["fingerprint"]})
    # Only an explicit, separate import may create a strategy. Never start the model.
    result = box.flow.import_items([{"filename": "trial.md", "code": "trial", "source_ref": ref}])
    assert result["results"][0]["ok"], result
    directory = box.flow.root / "trial"
    capture = state.read(directory)["source_capture"]
    assert SourceArchive(box.flow.data_dir / "source_archive").verify(capture["archive"]) == raw
    rendered = (directory / state.SOURCE_DIR / state.ORIGINAL_NAME).read_text()
    assert formula in rendered and prepared_archive_text(raw, capture, 500000)[0] == rendered
    revision = next((box.directory / ".整理稿").glob("*/整理稿.md"))
    revision.write_text("forged")
    with pytest.raises(PlanError):
        box.resolve_source(ref)
    assert not box.rescan()["ideas"][0]["generation_eligible"]
    # Retry uses the archived source, independent of changes made in the inbox.
    box.flow._copy_safe_sources(directory, tmp_path / "retry")
    assert (tmp_path / "retry" / state.ORIGINAL_NAME).read_text() == rendered
    capture["archive"]["repair"]["markdown"] = "0" * 64
    with pytest.raises(FlowError):
        prepared_archive_text(raw, capture, 500000)


def test_already_valid_siblings_keep_original_fingerprint_and_archive(example, monkeypatch):
    box = example
    evidence = ("2. 证据索引\n| 局部证据号 | 模态 | 时间戳或定位 | 短原句 | 核对限制 |\n"
                "| E01 | 字幕 | 00:01:00 | 价格穿越均线 | 仅作规则原句 |\n")
    original = _bundle().replace("1.3. 3.", evidence + "1.3. 3.")
    (box.directory / "multi.md").write_text(original.replace("SOURCE1-1", SPLIT.replace("E001", "E01")))
    rows = box.rescan()["ideas"]
    token = rows[0]["repair"]["id"]
    sibling = box._index["ideas"][1]
    ref = {k: sibling[k] for k in ("key", "fingerprint")}
    original = box.resolve_source(ref)
    assert rows[1]["generation_eligible"] and "repair" not in rows[1]
    monkeypatch.setattr(repair_codex, "run_codex", lambda *a: REPLY)
    box.repairs.enqueue([token])
    after = wait_idle(box)
    assert after["ideas"][0]["sampling_eligible"], after["repairs"]
    assert box.resolve_source(ref) == original
    assert "repaired" not in after["ideas"][1]


def test_external_dependencies_stay_blocked(example, monkeypatch):
    path, key = seed(example, damaged(cot="必須依據每週 COT 非商業淨持倉方向交易"))
    monkeypatch.setattr(repair_codex, "run_codex", lambda *a: REPLY)
    example.repairs.enqueue([key])
    row = wait_idle(example)["ideas"][0]
    assert row.get("repaired") and row["blocked"] and not row["sampling_eligible"]
    with pytest.raises(PlanError, match="COT"):
        example.create([row["key"]], {})


def test_truncated_packet_never_sent_and_no_bypass_from_post(example):
    path = example.directory / "empty.md"
    path.write_text(damaged().split("变体数：")[0] + "变体数：")
    entry = example.rescan()["unparsed_sources"][0]
    token = entry["repair"]["id"]
    for bad in (None, [], ["../x"], [token, "bad"], [{}], "bad", [token] * 101):
        with pytest.raises(PlanError):
            example.repairs.enqueue(bad)
    with pytest.raises(FlowError):
        endpoint.change(example.flow, example, endpoint.REPAIRS, {"ids": [token], "prompt": "any"})
    assert example.repairs.enqueue([token])["accepted"] == 1
    v = wait_idle(example)
    assert not v["ideas"] and v["unparsed_sources"][0]["repair"]["state"] == "manual"
    assert example.repairs.enqueue([token])["accepted"] == 0
    assert not (example.directory / ".整理稿").exists()


@pytest.mark.parametrize("reply", ['{"apply":[]}', REPLY])
def test_old_decline_rechecked_once_only_with_new_evidence(example, tmp_path, monkeypatch, reply):
    box, calls = example, []
    extra = "\n| E002 | 字幕 | 00:02:00 | 中段 | 原句 |\n| E003 | 字幕 | 00:03:00 | 末段 | 原句 |"
    content = damaged().replace("仅作规则原句 |", "仅作规则原句 |" + extra)
    content = content.replace(SPLIT + " | 明确 | E001", SPLIT + " | 明确 | E001—E003")
    for filename, text in (("new", content), ("unchanged", damaged()), ("modified", content), ("other", content)):
        (box.directory / f"{filename}.md").write_text(text.replace("均线测试包", filename))
    ids = {row["path"].split("/")[-1]: row["repair"]["id"] for row in box.rescan()["ideas"]}
    assert len(ids) == 4
    assert box.shutdown(timeout=2)
    # Version 1 stored only the outcome. Different refusals and replaced sources stay closed.
    declined = "Codex 無法從原文核實修復，請補上完整規則或清單。"
    jobs = [dict(id=key, state="manual", message=declined if name != "other.md" else "原稿欄位不完整")
            for name, key in ids.items()]
    box.repairs.path.write_text(json.dumps(dict(version=1, revision="0" * 32, jobs=jobs, last=None)))
    old = box.repairs.path.read_bytes()
    (box.directory / "modified.md").write_text("new file")

    def provider(flow, prompt, stop):
        calls.append(json.loads(prompt.split("\n", 1)[1])["文內依據"]["文內證據"])
        return reply

    monkeypatch.setattr(repair_codex, "run_codex", provider)
    restarted = Inbox(box.flow, directory=box.directory, plan_path=tmp_path / "plan.json")
    key = ids["new.md"]
    try:
        view = wait_idle(restarted)
        states = {r["repair"]["id"]: r["repair"]["state"] for r in view["ideas"]}
        assert states == {k: "available" if k == key else "manual" for k in ids.values()}
        assert not calls and box.repairs.path.read_bytes() == old
        assert restarted.repairs.enqueue([*ids.values(), key])["accepted"] == 1
        final = wait_idle(restarted)
        assert calls == [[["E001", "00:01:00"], ["E002", "00:02:00"], ["E003", "00:03:00"]]]
        assert final["counts"]["ideas_sampling_eligible"] == int(reply == REPLY)
        assert not restarted.plan.status()["plan"] and not list(state.list_dirs(box.flow.root))
        assert (box.directory / "new.md").read_text() == content.replace("均线测试包", "new")
    finally:
        restarted.shutdown()
    again = Inbox(box.flow, directory=box.directory, plan_path=tmp_path / "plan.json")
    try:
        if reply == REPLY:
            assert wait_idle(again)["counts"]["ideas_sampling_eligible"] == 1
        else:
            assert again.repairs.enqueue([key])["accepted"] == 0
            assert all(row["repair"]["state"] == "manual" for row in wait_idle(again)["ideas"])
        assert len(calls) == 1
    finally:
        again.shutdown()


def test_reject_changed_file_while_codex_works_and_accept_new_identity(example, monkeypatch):
    source, key = seed(example)
    count, done = [], threading.Event()

    def slow(*_):
        count.append(1)
        done.wait(5)
        return REPLY

    monkeypatch.setattr(repair_codex, "run_codex", slow)
    example.repairs.enqueue([key])
    wait_for(lambda: bool(count))
    try:
        assert example.repairs.enqueue([key])["accepted"] == 0
        source.write_text(damaged().replace("SMA(20)", "SMA(10)"))
        new_key = example.rescan()["ideas"][0]["repair"]["id"]
        assert new_key != key
    finally:
        done.set()
    assert wait_idle(example)["ideas"][0]["review_reason"]
    assert len(count) == 1 and not (example.directory / ".整理稿").exists()
    with pytest.raises(PlanError):
        example.repairs.enqueue([key])
    example.repairs.enqueue([new_key])
    assert wait_idle(example)["ideas"][0]["sampling_eligible"]


def test_malformed_response_can_be_retried_without_changing_original(example, monkeypatch):
    path, key = seed(example)
    monkeypatch.setattr(repair_codex, "run_codex", lambda *a: '{"apply":[1],"replace":"SMA(0)"}')
    example.repairs.enqueue([key])
    listing = wait_idle(example)
    assert listing["ideas"][0]["repair"]["state"] == "failed"
    assert listing["ideas"][0]["review_reason"] and path.read_text() == damaged()


def test_maintenance_pause_slot_limits_restart_and_quota(example, monkeypatch, tmp_path):
    box = example
    for k in ("ABC", "XYZ"):
        (box.directory / f"{k}.md").write_text(damaged().replace("均线测试包", k))
    ids = [r["repair"]["id"] for r in box.rescan()["ideas"]]
    calls = []

    def quota(*_):
        calls.append(1)
        raise repair_codex.RepairError("額度不足", stop_batch=True)

    monkeypatch.setattr(repair_codex, "run_codex", quota)
    flow = box.flow
    flow.set_admission_check(lambda: False)
    box.repairs.enqueue(ids)
    time.sleep(0.1)
    assert not calls and box.repairs.snapshot()["queued"] == 2
    assert box.shutdown(timeout=2)
    flow.set_admission_check(lambda: True)
    with flow.background_slot() as busy:
        assert busy
        restarted = Inbox(flow, directory=box.directory, plan_path=tmp_path / "plan.json")
        assert restarted.repairs.snapshot()["queued"] == 2
        with flow.background_slot() as again:
            assert not again
        flow.paused = True
    try:
        time.sleep(0.6)
        assert not calls
        flow.paused = False
        assert all(r["repair"]["state"] == "failed" for r in wait_idle(restarted)["ideas"])
        assert calls == [1]
        monkeypatch.setattr(repair_codex, "run_codex", lambda *a: REPLY)
        restarted.repairs.enqueue(ids[:1])
        assert sum(r["generation_eligible"] for r in wait_idle(restarted)["ideas"]) == 1
    finally:
        restarted.shutdown()


def test_http_owner_repair_word_document_and_duplicate_click(sample, monkeypatch):
    e = sample
    folder = e.tmp / "inbox"
    folder.mkdir()
    doc = folder / "aB123456789_v2.7.md.docx"
    body = "".join(f"<w:p><w:r><w:t>{escape(s)}</w:t></w:r></w:p>" for s in damaged().splitlines())
    with zipfile.ZipFile(doc, "w") as archive:
        archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                           f"<w:body>{body}</w:body></w:document>")
    original = doc.read_bytes()
    called, unblock = threading.Event(), threading.Event()

    def run(flow, prompt, stop):
        called.set()
        unblock.wait(5)
        return REPLY

    monkeypatch.setattr(repair_codex, "run_codex", run)
    with owner(e) as client, console(e) as web:
        assert post(web, "/api/inbox/scan", client.read(endpoint.PLAN)["expected"])[0] == 200
        first = _req(web, "GET", "/api/inbox")[1]
        expected = first["expected"]
        ids = [first["ideas"][0]["repair"]["id"]]
        assert post(web, endpoint.REPAIRS, None, ids=ids)[0] == 409
        assert post(web, endpoint.REPAIRS, {**expected, "queue": {}}, ids=ids)[0] == 409
        assert _req(web, "POST", endpoint.REPAIRS, {"ids": ids})[0] == 403
        try:
            assert post(web, endpoint.REPAIRS, expected, ids=ids)[1]["accepted"] == 1
            assert called.wait(5)
            assert post(web, endpoint.REPAIRS, expected, ids=ids)[1]["skipped"] == 1
            status = _req(web, "GET", endpoint.PLAN)[1]
            assert status["repairs"]["running"] == 1 and not status["plan"]
        finally:
            unblock.set()
        wait_for(lambda: client.read(endpoint.PLAN)["repairs"]["last"])
        view = _req(web, "GET", "/api/inbox")[1]
        assert view["ideas"][0]["sampling_eligible"], view["repairs"]
        assert view["ideas"][0]["key"] == "aB123456789:I01"
        assert doc.read_bytes() == original and not e.calls()
        assert not client.list()["tasks"] and not client.read(endpoint.PLAN)["plan"]


def test_cancel_waiting_excludes_running_and_protects_newer_snapshot(example, monkeypatch):
    box = example
    for name in ("one", "two"):
        (box.directory / f"{name}.md").write_text(damaged().replace("均线测试包", name))
    tokens = [row["repair"]["id"] for row in box.rescan()["ideas"]]
    claimed, finish = threading.Event(), threading.Event()
    calls = []

    def pending(flow, prompt, stop):
        calls.append(1)
        claimed.set()
        finish.wait(5)
        return REPLY

    monkeypatch.setattr(repair_codex, "run_codex", pending)
    queued = box.repairs.enqueue(tokens)
    try:
        assert claimed.wait(4)
        with pytest.raises(PlanError):
            box.repairs.cancel_waiting(queued["repairs"]["revision"])
        now = box.repairs.snapshot()
        reply = endpoint.change(box.flow, box, endpoint.REPAIRS + "/cancel", {"revision": now["revision"]})
        assert reply["cancelled"] == 1
        assert reply["repairs"]["running"] == 1 and reply["repairs"]["queued"] == 0
    finally:
        finish.set()
    view = wait_idle(box)
    assert calls == [1] and view["ideas"][1]["repair"]["state"] == "available"
    assert view["ideas"][0]["repaired"] and box.plan.status()["plan"] is None


def test_interrupted_work_is_not_relaunched_on_startup(example, monkeypatch, tmp_path):
    source, token = seed(example)
    entered = threading.Event()

    def interrupt(flow, prompt, stop):
        entered.set()
        assert stop.wait(5)
        raise repair_codex.RepairError("已停止")

    monkeypatch.setattr(repair_codex, "run_codex", interrupt)
    example.repairs.enqueue([token])
    assert entered.wait(4)
    snapshot = example.repairs.path.read_bytes()
    assert example.shutdown(timeout=3)
    # A hard termination persisted only the running state.
    example.repairs.path.write_bytes(snapshot)
    box = Inbox(example.flow, directory=example.directory, plan_path=tmp_path / "plan.json")
    try:
        assert box.repairs.thread is None
        assert box.list()["ideas"][0]["repair"]["state"] == "failed"
        assert source.read_text() == damaged()
    finally:
        box.shutdown()


def test_failed_index_publication_does_not_leak_revision(example, monkeypatch):
    source, token = seed(example)
    original = example.index_path.read_bytes()
    monkeypatch.setattr(repair_codex, "run_codex", lambda *args: REPLY)

    def no_space(*_):
        raise OSError("disk full")

    monkeypatch.setattr(scan, "write_index", no_space)
    example.repairs.enqueue([token])
    view = wait_idle(example)
    assert not view["ideas"][0]["generation_eligible"]
    assert view["ideas"][0]["repair"]["state"] == "failed"
    assert source.read_text() == damaged() and example.index_path.read_bytes() == original
    assert not scan.scan([example.directory])["ideas"][0].get("repaired")


def test_replaced_with_symlink_before_repair_is_never_sent(example, monkeypatch, tmp_path):
    source, token = seed(example)
    outside = tmp_path / "outside.md"
    source.rename(outside)
    source.symlink_to(outside)
    called = []
    monkeypatch.setattr(repair_codex, "run_codex", lambda *a: called.append(1))
    example.repairs.enqueue([token])
    assert wait_idle(example)["ideas"][0]["repair"]["state"] == "manual"
    assert not called and outside.read_text() == damaged()


def test_unparsed_with_surviving_rows_can_return_to_normal_inbox(example, monkeypatch):
    text = _packet_text().replace('4. 单个想法', '4. 單個想法')
    raw = '\n'.join(line.removeprefix('|').strip() if line.startswith('|') else line for line in text.splitlines())
    (example.directory / "layout.md").write_text(raw)
    first = example.rescan()
    assert not first["ideas"] and len(first["unparsed_sources"]) == 1

    def approve(flow, prompt, stop):
        body = json.loads(prompt.splitlines()[-1])
        if body["文內依據"]["文內證據"] != [["E001", "00:01:00"]]:
            return '{"apply":[]}'
        return json.dumps({"apply": [p["序號"] for p in body["候選"]]})

    monkeypatch.setattr(repair_codex, "run_codex", approve)
    example.repairs.enqueue([first["unparsed_sources"][0]["repair"]["id"]])
    listing = wait_idle(example)
    assert len(listing["ideas"]) == 1 and not listing["unparsed_sources"], listing["repairs"]
    assert listing["ideas"][0]["sampling_eligible"]
    assert "价格穿越均线" in example.detail(listing["ideas"][0]["key"])["preview"]
    assert not example.plan.status()["plan"]


def test_recovered_drop_receipt_cannot_auto_dispatch_a_repair(example, monkeypatch, tmp_path):
    from fx.inbox.drop import DropIntake

    source, key = seed(example)
    monkeypatch.setattr(repair_codex, "run_codex", lambda *args: REPLY)
    example.repairs.enqueue([key])
    assert wait_idle(example)["ideas"][0]["sampling_eligible"]
    drop = DropIntake(example, tmp_path / "drop", log_path=tmp_path / "delivery.jsonl",
                      start_thread=False, auto_plan=True)
    try:
        drop._pending_rels.add(str(source.relative_to(tmp_path)))
        drop._delivery_id = "pending-before-repair"
        assert drop._scan_and_plan()["planned"] is None
        assert example.plan.status()["plan"] is None
    finally:
        drop.shutdown()


def test_damaged_queue_never_replays_a_partial_batch(example, monkeypatch, tmp_path):
    source, token = seed(example)
    assert example.shutdown(timeout=3)
    example.repairs.path.write_text(json.dumps({
        "version": 1, "revision": "a" * 32, "last": None,
        "jobs": [{"id": token, "state": "queued", "message": ""}, {"id": "bad"}]
    }))
    restarted = Inbox(example.flow, directory=example.directory, plan_path=tmp_path / "plan.json")
    try:
        assert restarted.repairs.thread is None
        assert restarted.repairs.snapshot()["queued"] == 0
        assert restarted.list()["ideas"][0]["repair"]["state"] == "unavailable"
        with pytest.raises(PlanError):
            restarted.repairs.enqueue([token])
    finally:
        restarted.shutdown()
