"""A worker transport failure is a display fact, independent of dispatch and retry eligibility."""
import json
import subprocess

import pytest

from fx.data import config
from fx.screen import worker_failure
from fx.screen.core import submission_snapshot
from fx.web.optimize_remote import _worker_payload
from fx.web.screen_jobs import ScreenJobManager, _failure_message
from test_screen_api_jobs import _request, screen_site  # noqa: F401 - isolated HTTP server fixture


@pytest.fixture
def reports(tmp_path, monkeypatch):
    jid, tag, attempt = "f" * 12, "screen-aaaaaaaaaaaa", "bbbbbbbb"
    result = subprocess.CompletedProcess([], 255, "example output", "Timeout, server fixture.invalid not responding.\n")
    with monkeypatch.context() as patch:
        patch.setattr(config, "ROOT", tmp_path)
        with pytest.raises(RuntimeError) as caught:
            _worker_payload(result, tag=tag, attempt=attempt, host_id="office")
    trace = f'Traceback (most recent call last):\n  File "screen.py", line 5\nRuntimeError: {caught.value}\n'
    job = {"id": jid, "state": "error", "message": _failure_message(trace), "worker": "office",
           "diagnostic": f".cache/screen-diagnostics/{jid}.txt"}
    screen = tmp_path / job["diagnostic"]
    screen.parent.mkdir()
    screen.write_text(trace, encoding="utf-8")
    worker = tmp_path / ".cache/worker-diagnostics" / f"{tag}-{attempt}.txt"
    return job, screen, worker


def test_saved_timeout_in_detail_and_listing_preserves_manual_retry(screen_site, reports, tmp_path, monkeypatch):
    server, started, _ = screen_site
    job, _, worker = reports
    current = json.loads((server.app.strategies_dir / "sample/凍結.json").read_text())["current"]
    submission = submission_snapshot()
    saved = {**job, "code": "sample", "name": "Sample", "version": 1, "source": "automatic",
             **{k: current[k] for k in ("sheet_sha256", "code_sha256")},
             "rules_submission": submission, "progress": "發生錯誤", "progress_detail": None,
             "worker_requested": "auto", "worker_label": "Office", "finished": "2026-11-14T01:00:00Z"}
    queue = tmp_path / "saved-queue/jobs.json"
    queue.parent.mkdir()
    queue.write_text(json.dumps({"schema": 1, "auto_enabled": True, "jobs": [saved]}), encoding="utf-8")
    stored = queue.read_bytes()
    pending = worker.with_suffix(".pending")
    worker.rename(pending)
    manager = ScreenJobManager(server.app.strategies_dir, server.app.data_dir, state_dir=queue.parent,
                               cwd=tmp_path, runner=lambda *a, **kw: pytest.fail("a read dispatched a screen"))
    try:
        with monkeypatch.context() as patch:
            patch.setattr(server, "screen_jobs", manager)
            # If the message starts matching the automatic retry keywords, membership must
            # not mask that regression. Manual recovery already permits this exact freeze.
            patch.setattr("fx.web.screen_jobs._batch_screen_timeframe", lambda *args: "M5")
            status, before = _request(server, "GET", "/api/screen/sample/job")
            assert status == 200 and before["eligible"] and before["recovery"]["kind"] == "retry"
            assert before["auto_retry_pending"] is False and "failure_kind" not in before
            assert manager._auto_attempt("sample", current, None, submission) == (False, None)

            pending.rename(worker)
            status, detail = _request(server, "GET", "/api/screen/sample/job")
            assert status == 200 and detail == {**before, "failure_kind": "worker_timeout"}
            status, listing = _request(server, "GET", "/api/screen/jobs")
            listed, = listing["jobs"]
            assert status == 200 and listed["failure_kind"] == "worker_timeout"
            assert listed["message"] == detail["message"] == saved["message"]
            assert listed["diagnostic"] == detail["diagnostic"] == saved["diagnostic"]
            assert "fixture.invalid" not in json.dumps([detail, listed])
            assert "failure_kind" not in manager._jobs[job["id"]] and not started.is_set()
            assert manager._auto_attempt("sample", current, None, submission) == (False, None)
    finally:
        manager.shutdown()
    assert queue.read_bytes() == stored


@pytest.mark.parametrize(("source", "old", "new"), [
    ("screen", "screen-aaaaaaaaaaaa", "screen-cccccccccccc"),
    ("screen", "返回碼 255", "返回碼 1"),
    ("worker", "host=office", "host=another-worker"),
    ("worker", "tag=screen-aaaaaaaaaaaa", "tag=screen-cccccccccccc"),
    ("worker", "attempt=bbbbbbbb", "attempt=dddddddd"),
    ("worker", "returncode=255", "returncode=1"),
    ("worker", "Timeout, server fixture.invalid not responding.", "Permission denied (publickey)."),
    ("worker", "Timeout, server fixture.invalid not responding.", "application TimeoutError"),
    ("worker", "example output\n\n[stderr tail]\nTimeout, server fixture.invalid not responding.",
     "example output\n\n[stderr tail]\nTimeout, server fixture.invalid not responding.\n\n[stderr tail]\n"),
])
def test_unrelated_or_mismatched_diagnostic_is_inconclusive(tmp_path, reports, source, old, new):
    job, screen, worker = reports
    file = screen if source == "screen" else worker
    original = file.read_text(encoding="utf-8")
    assert old in original
    file.write_text(original.replace(old, new), encoding="utf-8")
    assert worker_failure.worker_failure_kind(tmp_path, job) is None


@pytest.mark.parametrize("change", [
    {"state": "done"}, {"worker": "local"}, {"worker": None}, {"worker": "office\nattempt=bbbbbbbb"},
    {"id": "../ffffffffffff"}, {"diagnostic": ".cache/screen-diagnostics/cccccccccccc.txt"},
    {"diagnostic": "../screen-diagnostics/ffffffffffff.txt"},
    {"message": "工作站未回傳有效回測結果（返回碼 255）", "failure_kind": "worker_timeout"},
])
def test_job_requires_a_reference_to_its_own_failed_attempt(tmp_path, reports, change):
    job, _, _ = reports
    assert worker_failure.worker_failure_kind(tmp_path, {**job, **change}) is None


@pytest.mark.parametrize("part", ["cache", "screen_dir", "worker_dir", "screen", "worker"])
def test_cached_diagnosis_is_withdrawn_if_a_path_becomes_a_symlink(tmp_path, reports, part):
    job, screen, worker = reports
    assert worker_failure.worker_failure_kind(tmp_path, job) == "worker_timeout"
    path = {"cache": screen.parent.parent, "screen_dir": screen.parent, "worker_dir": worker.parent,
            "screen": screen, "worker": worker}[part]
    moved = path.rename(tmp_path / "moved")
    path.symlink_to(moved)
    assert worker_failure.worker_failure_kind(tmp_path, job) is None


def test_polls_reuse_verified_classification_until_evidence_changes(tmp_path, reports, monkeypatch):
    job, _, worker = reports
    calls = []
    verify = worker_failure._verified_kind

    def observed(*args):
        calls.append(True)
        return verify(*args)

    monkeypatch.setattr(worker_failure, "_verified_kind", observed)
    for _ in range(3):
        assert worker_failure.worker_failure_kind(tmp_path, job) == "worker_timeout"
    assert len(calls) == 1
    body = worker.read_text(encoding="utf-8")
    worker.write_text(body.replace("Timeout, server fixture.invalid not responding.", "Connection refused."),
                      encoding="utf-8")
    assert worker_failure.worker_failure_kind(tmp_path, job) is None
    assert len(calls) == 2
