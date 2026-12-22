"""投遞資料夾自動導入：寫完才搬、校驗後才刪原檔、重複檔、掃描後自動排進轉換計劃。全部在 tmp 目錄。"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from fx.inbox import scan
from fx.inbox.drop import DropIntake
from fx.inbox.service import Inbox
from test_inbox_ingest import _flow, _packet_text


class FakeInbox:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._index = scan.scan([self.directory], self.directory / "_索引.json")
        self.scans = 0
        self.plan = None

    def rescan(self):
        self.scans += 1
        self._index = scan.scan([self.directory], self.directory / "_索引.json", prev=self._index)
        return {"ideas": []}


def _later():
    return time.time() + 3600


def _intake(inbox, tmp_path, **kw):
    kw.setdefault("clock", _later)
    kw.setdefault("settle_s", 10)
    return DropIntake(inbox, tmp_path / "投遞", log_path=tmp_path / "log.jsonl", start_thread=False, **kw)


def _log(tmp_path):
    return [json.loads(x) for x in (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()]


def _delivered(inbox):
    return sorted(p for p in (inbox.directory / "視頻md").rglob("*") if p.is_file())


def test_moves_only_after_file_is_stable_then_verifies_and_deletes_original(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)
    src = intake.drop_dir / "想法.md"
    src.write_text(_packet_text(), encoding="utf-8")
    raw = hashlib.sha256(src.read_bytes()).hexdigest()

    assert intake.process_once()["moved"] == []          # 第一次看到：還不知道寫完沒有
    with open(src, "a", encoding="utf-8") as f:            # 還在寫
        f.write("\n補一行。\n")
    raw = hashlib.sha256(src.read_bytes()).hexdigest()
    assert intake.process_once()["moved"] == [] and src.exists()

    out = intake.process_once()                            # 連續兩輪一樣 ⟹ 寫完
    assert len(out["moved"]) == 1 and not src.exists()
    (target,) = _delivered(inbox)
    assert target.parent.name.startswith("投遞-") and target.name == "想法.md"
    assert hashlib.sha256(target.read_bytes()).hexdigest() == raw
    assert not list(target.parent.glob(".*.part"))
    assert inbox.scans == 1
    assert any(f["rel"] == out["moved"][0]["rel"] for f in inbox._index["files"])
    assert [r["action"] for r in _log(tmp_path)][:1] == ["moved"]


def test_recently_modified_file_waits_for_settle_time(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path, clock=time.time, settle_s=60)
    src = intake.drop_dir / "剛寫好.md"
    src.write_text(_packet_text(), encoding="utf-8")
    for _ in range(3):
        assert intake.process_once()["moved"] == []
    assert src.exists() and _delivered(inbox) == []


def test_copy_verification_failure_keeps_original_and_gives_up_after_three(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")

    def bad_copy(a, b):
        Path(b).write_bytes(Path(a).read_bytes() + b"x")

    intake = _intake(inbox, tmp_path, copy=bad_copy)
    src = intake.drop_dir / "壞.md"
    src.write_text(_packet_text(), encoding="utf-8")
    for _ in range(6):
        assert intake.process_once()["moved"] == []
    assert src.exists() and _delivered(inbox) == []
    assert not list((inbox.directory / "視頻md").rglob(".*.part"))
    actions = [r["action"] for r in _log(tmp_path)]
    assert actions.count("verify_failed") == 3 and actions[-1] == "gave_up"
    assert inbox.scans == 0


def test_duplicate_of_existing_inbox_content_is_deleted_without_copy(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")
    (inbox.directory / "舊.md").write_text(_packet_text(), encoding="utf-8")
    inbox.rescan()
    intake = _intake(inbox, tmp_path)
    src = intake.drop_dir / "另一個名字.md"
    src.write_text(_packet_text() + "\n", encoding="utf-8")   # 位元組不同，內容指紋相同
    intake.process_once()
    out = intake.process_once()
    assert len(out["duplicates"]) == 1 and not src.exists()
    assert _delivered(inbox) == [] and (inbox.directory / "舊.md").exists()
    assert _log(tmp_path)[-1]["action"] == "duplicate"


def test_unknown_suffix_and_hidden_files_are_left_alone(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)
    keep = [intake.drop_dir / "影片.mp4", intake.drop_dir / ".DS_Store", intake.drop_dir / "~$草稿.docx"]
    for p in keep:
        p.write_bytes(b"data")
    (intake.drop_dir / "子資料夾").mkdir()
    for _ in range(3):
        intake.process_once()
    assert all(p.exists() for p in keep) and _delivered(inbox) == []
    assert [r["action"] for r in _log(tmp_path)] == ["ignored"]


def test_same_name_with_different_content_gets_new_name(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)
    for text in (_packet_text(), _packet_text(multi_timeframe=False)):
        src = intake.drop_dir / "同名.md"
        src.write_text(text, encoding="utf-8")
        intake.process_once()
        intake.process_once()
        assert not src.exists()
    assert [p.name for p in _delivered(inbox)] == ["同名 (2).md", "同名.md"]


def test_paused_console_does_not_touch_drop_folder(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path, should_run=lambda: False)
    src = intake.drop_dir / "想法.md"
    src.write_text(_packet_text(), encoding="utf-8")
    for _ in range(3):
        assert intake.process_once().get("paused")
    assert src.exists()


def test_new_ideas_are_scanned_and_planned_and_appended_to_running_plan(tmp_path):
    flow = _flow(tmp_path)
    directory = tmp_path / "收件"
    directory.mkdir()
    inbox = Inbox(flow, directory=directory, plan_path=tmp_path / "plan.json")
    try:
        inbox.plan.shutdown()                               # 測試裡手動推進
        intake = DropIntake(inbox, tmp_path / "投遞", log_path=tmp_path / "log.jsonl", start_thread=False,
                            clock=_later, settle_s=1)
        (intake.drop_dir / "a.md").write_text(_packet_text(), encoding="utf-8")
        intake.process_once()
        out = intake.process_once()
        planned = out["planned"]
        assert planned["created"] and len(planned["added"]) == 1
        first = planned["added"][0]
        plan = inbox.plan.status()["plan"]
        assert plan["state"] == "running" and [it["key"] for it in plan["items"]] == [first]
        assert plan["settings"]["ruling_mode"] == "ai"

        # 第二份：追加進同一個計劃；需 COT 的想法不排入、只記錄
        (intake.drop_dir / "b.md").write_text(_packet_text(multi_timeframe=False), encoding="utf-8")
        (intake.drop_dir / "c.md").write_text(
            _packet_text(cot="必須依據每週 COT 非商業淨持倉方向交易").replace("均线测试包", "COT 測試包"),
            encoding="utf-8")
        intake.process_once()
        out = intake.process_once()
        assert len(out["moved"]) == 2
        assert not out["planned"]["created"] and out["planned"]["plan"] == plan["id"]
        plan2 = inbox.plan.status()["plan"]
        assert len(plan2["items"]) == 2 and plan2["items"][0]["key"] == first
        scanned = [r for r in _log(tmp_path) if r["action"] == "scanned"][-1]
        assert len(scanned["eligible"]) == 1 and len(scanned["skipped"]) == 1
        assert "COT" in scanned["skipped"][0]["why"] and scanned["not_packets"] == []
        assert not list((tmp_path / "投遞").iterdir())
    finally:
        inbox.shutdown()
        flow.shutdown()


def test_scan_busy_is_retried_next_round(tmp_path):
    from fx.inbox.plan import PlanError

    inbox = FakeInbox(tmp_path / "收件")
    real = inbox.rescan
    busy = [True]

    def rescan():
        if busy.pop() if busy else False:
            raise PlanError(409, "正在掃描收件")
        return real()

    inbox.rescan = rescan
    intake = _intake(inbox, tmp_path)
    (intake.drop_dir / "a.md").write_text(_packet_text(), encoding="utf-8")
    intake.process_once()
    assert intake.process_once()["scanned"] is False
    assert intake.process_once()["scanned"] is True and inbox.scans == 1


def test_free_form_note_is_moved_but_reported_as_not_a_packet(tmp_path):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)
    (intake.drop_dir / "筆記.md").write_text("# 研究筆記\n\n只是一般筆記，不是交接包。\n", encoding="utf-8")
    intake.process_once()
    intake.process_once()
    scanned = _log(tmp_path)[-1]
    assert scanned["action"] == "scanned" and len(scanned["not_packets"]) == 1
    assert "不是交接包" in scanned["reason"]


def test_zip_archive_unpacks_nested_docs_deduplicates_skips_macos_meta_and_deletes_zip(tmp_path):
    import zipfile

    inbox = FakeInbox(tmp_path / "收件")
    (inbox.directory / "既有.md").write_text(_packet_text(), encoding="utf-8")
    inbox.rescan()

    intake = _intake(inbox, tmp_path)
    zpath = intake.drop_dir / "drive-download-batch.zip"
    text_a = _packet_text(multi_timeframe=False)
    text_b = "# 第二份不同內容\n\n另一份獨立交接筆記。\n"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("__MACOSX/._a.md", b"appledouble")
        zf.writestr("sub/.DS_Store", b"dsstore")
        zf.writestr("sub/~$lock.docx", b"wordlock")
        zf.writestr("sub1/同名.md", text_a.encode("utf-8"))
        zf.writestr("sub2/同名.md", text_b.encode("utf-8"))
        zf.writestr("dup/重複.md", (_packet_text() + "\n").encode("utf-8"))

    # 第一輪僅觀察穩定度，不提前解包或刪檔
    assert intake.process_once()["moved"] == [] and zpath.exists()
    out = intake.process_once()
    assert not zpath.exists()
    assert len(out["moved"]) == 2 and len(out["duplicates"]) == 1
    delivered = _delivered(inbox)
    assert [p.name for p in delivered] == ["同名 (2).md", "同名.md"]
    contents = {p.read_text(encoding="utf-8") for p in delivered}
    assert contents == {text_a, text_b}
    logs = _log(tmp_path)
    unpacked = next(r for r in logs if r["action"] == "unpacked")
    assert unpacked["members"] == 3 and unpacked["moved_count"] == 2 and unpacked["duplicate_count"] == 1
    assert inbox.scans == 2


def test_zip_fail_closed_on_unsupported_member_traversal_or_verify_failure(tmp_path, monkeypatch):
    import zipfile
    import fx.inbox.drop as drop_mod

    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)

    # 1) 含非文件格式（如 .mp4）時為防遺漏，整包不動、不刪除原 zip
    mixed = intake.drop_dir / "mixed.zip"
    with zipfile.ZipFile(mixed, "w") as zf:
        zf.writestr("ok.md", _packet_text())
        zf.writestr("clip.mp4", b"video")
    intake.process_once()
    intake.process_once()
    assert mixed.exists() and _delivered(inbox) == []
    assert any(r["action"] == "ignored" and r["file"] == "mixed.zip" for r in _log(tmp_path))
    mixed.unlink()

    # 2) 路徑穿越 ../ 條目：整包拒絕並保留原 zip
    trav = intake.drop_dir / "traversal.zip"
    with zipfile.ZipFile(trav, "w") as zf:
        zf.writestr("../escape.md", "bad")
    intake.process_once()
    intake.process_once()
    assert trav.exists() and not (tmp_path / "escape.md").exists() and _delivered(inbox) == []
    trav.unlink()

    # 3) 落盤校驗失敗或超過解壓上限：已寫出的前序檔案全數回滾，原 zip 保留
    def bad_second_copy(n_holder):
        def _cp(a, b):
            n_holder[0] += 1
            data = Path(a).read_bytes()
            Path(b).write_bytes(data + (b"corrupt" if n_holder[0] == 2 else b""))
        return _cp

    bad_intake = _intake(inbox, tmp_path, copy=bad_second_copy([0]))
    good_zip = bad_intake.drop_dir / "rollback.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("first.md", "first doc")
        zf.writestr("second.md", "second doc")
    bad_intake.process_once()
    bad_intake.process_once()
    assert good_zip.exists() and _delivered(inbox) == []
    good_zip.unlink()

    # 4) 壓縮炸彈防護（流式解壓超過實際位元組上限時回滾並保留原 zip）
    monkeypatch.setattr(drop_mod, "ZIP_MAX_ENTRY_BYTES", 32)
    bomb_intake = _intake(inbox, tmp_path)
    bomb = bomb_intake.drop_dir / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("huge.txt", "A" * 200)
    bomb_intake.process_once()
    bomb_intake.process_once()
    assert bomb.exists() and _delivered(inbox) == []
