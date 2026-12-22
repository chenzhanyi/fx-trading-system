"""收件檔在投遞提交前後發生變動或 I/O 失敗時的歸檔與待掃描記錄。"""
import zipfile
from pathlib import Path

import pytest

from fx.inbox import scan
from test_inbox_drop import FakeInbox, _delivered, _intake


def _write_zip(path, members):
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in members.items():
            zf.writestr(name, text)


def test_older_index_without_file_identity_reparses_once_and_resumes_incremental_scan(tmp_path):
    (tmp_path / "note.txt").write_text("note")
    prior = scan.scan([tmp_path])
    entry, = prior["files"]
    for key in ("dev", "ino", "ctime_ns"):
        entry.pop(key)
    updated = scan.scan([tmp_path], prev=prior)
    assert updated["counts"]["parsed"] == 1 and updated["counts"]["reused"] == 0
    unchanged = scan.scan([tmp_path], prev=updated)
    assert unchanged["counts"]["parsed"] == 0 and unchanged["counts"]["reused"] == 1


@pytest.mark.parametrize("archive", [False, True], ids=["single", "zip"])
def test_source_replaced_after_pending_is_kept_and_imported_next_round(tmp_path, monkeypatch, archive):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)
    source = intake.drop_dir / ("bundle.zip" if archive else "note.md")
    replacement = tmp_path / source.name
    if archive:
        _write_zip(source, {"note.md": "first"})
        _write_zip(replacement, {"note.md": "second"})
    else:
        source.write_text("first")
        replacement.write_text("second")
    replacement_bytes = replacement.read_bytes()
    remember = intake._remember_copies

    def swap_after_pending(rels):
        remember(rels)
        replacement.replace(source)

    intake.process_once()
    with monkeypatch.context() as patch:
        patch.setattr(intake, "_remember_copies", swap_after_pending)
        assert intake.process_once()["scanned"]
    target, = _delivered(inbox)
    assert target.read_text() == "first" and source.read_bytes() == replacement_bytes
    assert not intake.process_once()["moved"]
    assert len(intake.process_once()["moved"]) == 1 and not source.exists()
    assert {p.read_text() for p in _delivered(inbox)} == {"first", "second"}


def test_duplicate_removed_after_pending_keeps_zip_for_retry(tmp_path, monkeypatch):
    inbox = FakeInbox(tmp_path / "收件")
    previous = inbox.directory / "old.md"
    previous.write_text("old")
    inbox.rescan()
    intake = _intake(inbox, tmp_path)
    source = intake.drop_dir / "bundle.zip"
    _write_zip(source, {"first.md": "# old", "second.md": "new"})
    remember = intake._remember_copies

    def move_after_pending(rels):
        remember(rels)
        previous.rename(tmp_path / "filed-elsewhere.md")

    intake.process_once()
    with monkeypatch.context() as patch:
        patch.setattr(intake, "_remember_copies", move_after_pending)
        result = intake.process_once()
    assert source.exists() and not result["duplicates"]
    assert [p.read_text() for p in _delivered(inbox)] == ["new"]
    retry = intake.process_once()
    assert len(retry["duplicates"]) == len(retry["moved"]) == 1
    assert not source.exists() and [p.read_text() for p in _delivered(inbox)] == ["# old", "new"]


def test_zip_close_failure_keeps_original_and_rolls_back_uncommitted_copies(tmp_path, monkeypatch):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)
    source = intake.drop_dir / "bundle.zip"
    _write_zip(source, {"note.md": "original"})
    close = zipfile.ZipFile.close

    def failed_close(archive):
        is_source = archive.fp is not None and archive.filename == str(source)
        close(archive)
        if is_source:
            raise OSError("關閉來源失敗")

    intake.process_once()
    with monkeypatch.context() as patch:
        patch.setattr(zipfile.ZipFile, "close", failed_close)
        assert not intake.process_once()["moved"]
    assert source.is_file() and not _delivered(inbox) and not intake._pending_path.exists()
    assert len(intake.process_once()["moved"]) == 1 and not source.exists()


def test_failed_success_log_cannot_roll_back_after_removing_source(tmp_path, monkeypatch):
    inbox = FakeInbox(tmp_path / "收件")
    intake = _intake(inbox, tmp_path)
    source = intake.drop_dir / "bundle.zip"
    _write_zip(source, {"note.md": "original"})
    log = intake._log

    def failed_log(action, **fields):
        if action == "unpacked":
            raise RuntimeError("寫成功記錄時中斷")
        return log(action, **fields)

    intake.process_once()
    monkeypatch.setattr(intake, "_log", failed_log)
    with pytest.raises(RuntimeError, match="寫成功記錄時中斷"):
        intake.process_once()
    assert not source.exists() and intake._pending_path.is_file()
    target, = _delivered(inbox)
    assert target.read_text() == "original"
    restarted = _intake(inbox, tmp_path)
    assert restarted.process_once()["scanned"] and not restarted._pending_path.exists()
    assert inbox.scans == 1


@pytest.mark.parametrize("replace_file", [True, False], ids=["same-bytes-new-file", "edited-in-place"])
def test_zip_rollback_leaves_a_user_replacement_or_edit(tmp_path, replace_file):
    inbox = FakeInbox(tmp_path / "收件")

    def copy(src, dst):
        if src.name.endswith("second.md"):
            first = Path(dst).parent / "first.md"
            if replace_file:
                replacement = tmp_path / "manual.md"
                replacement.write_text("old")
                replacement.replace(first)
            else:
                first.write_text("new")
            raise OSError("第二份暫時無法複製")
        Path(dst).write_bytes(Path(src).read_bytes())

    intake = _intake(inbox, tmp_path, copy=copy)
    source = intake.drop_dir / "bundle.zip"
    _write_zip(source, {"first.md": "old", "second.md": "second"})
    intake.process_once()
    assert not intake.process_once()["moved"] and source.exists()
    target, = _delivered(inbox)
    assert target.read_text() == ("old" if replace_file else "new")
    assert not intake._pending_path.exists()
