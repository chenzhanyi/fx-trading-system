import errno
import hashlib
import json
import signal
import ssl
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from urllib.parse import urljoin

import pytest

from fx.operations import connectivity, cot_schedule, cot_status
from scripts import cot_poll_live, service_runner


def _unavailable(_url):
    raise ConnectionError("offline")


@pytest.mark.parametrize("legacy_depth", [0, 5])
def test_schedule_repeated_failures_keep_one_verified_snapshot(tmp_path, monkeypatch, legacy_depth):
    now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(cot_status, "datetime", Clock)
    days = ", ".join(str(day) for day in range(1, 22))
    page = f"<h1>2026 Release Schedule</h1><tr><td>May</td><td>{days}</td></tr>".encode()

    def fetch(url):
        raw = page if url == cot_schedule.SCHEDULE_URL else b"corrections"
        return raw, url, now.isoformat()

    verified = cot_schedule.capture_schedule(tmp_path, now=now, fetcher=fetch, cot_root=tmp_path)
    assert verified["evidence_complete"] is True
    prior = verified
    for _ in range(legacy_depth):
        prior = {"state": "unknown", "evidence_complete": False, "last_verified_snapshot": prior}
    cot_status.update_status({"schedule": prior}, tmp_path)
    for _ in range(5):
        failed = cot_schedule.capture_schedule(tmp_path, now=now, fetcher=_unavailable)
        assert failed["state"] == "unknown"
        assert failed["last_verified_snapshot"] == verified
        assert cot_status.read_status(tmp_path)["schedule"] == failed


def test_schedule_never_verified_has_no_historical_snapshot(tmp_path):
    for _ in range(3):
        failed = cot_schedule.capture_schedule(tmp_path, fetcher=_unavailable)
        assert failed["last_verified_snapshot"] is None


@pytest.mark.parametrize("base_url", [
    "api-fxpractice.oanda.com", "https://[invalid", "https://tls-value-error.invalid",
])
def test_invalid_oanda_returns_one_failed_probe(monkeypatch, base_url):
    tls_hosts = []

    def tls(host):
        tls_hosts.append(host)
        if host in {None, "tls-value-error.invalid"}:
            raise ValueError("invalid host")
        return 5

    monkeypatch.setattr(connectivity, "check_tailscale", lambda: {"id": "tailscale", "ok": True})
    monkeypatch.setattr(connectivity, "_tcp", lambda *_args: 1)
    monkeypatch.setattr(connectivity, "_tls", tls)
    result = connectivity.run({"oanda": {"base_url": base_url}, "shadow": {"workers": {}}})
    assert {row["id"]: row["ok"] for row in result["results"]} == {
        "oanda": False, "cftc": True, "github": True, "bridge": True, "tailscale": True}
    assert result["ok"] is False
    assert None not in tls_hosts


def test_tls_certificate_failure_keeps_its_existing_diagnostic(monkeypatch):
    monkeypatch.setattr(connectivity, "_tls", Mock(side_effect=ssl.SSLCertVerificationError("certificate failed")))
    row = connectivity.check_tls("oanda", "OANDA 行情接口", "api-fxpractice.oanda.com")
    assert row["ok"] is False and "憑證驗證失敗" in row["detail"]


@pytest.mark.parametrize("signal_during_wait", [False, True])
def test_managed_runner_final_state_after_wait(tmp_path, monkeypatch, signal_during_wait):
    callbacks = {}
    monkeypatch.setattr(signal, "signal", lambda sig, callback: callbacks.update({sig: callback}))
    monkeypatch.setenv("FX_SERVICEHOST_PID", "456")
    monkeypatch.setenv("FX_SERVICEHOST_INSTANCE_ID", "fixture")
    real_wait = service_runner._wait_for_port

    def wait(host, port, owner, stopping):
        if signal_during_wait:
            callbacks[signal.SIGTERM](signal.SIGTERM, None)
        return real_wait(host, port, owner, stopping, timeout=0)

    monkeypatch.setattr(service_runner, "_wait_for_port", wait)
    state_path, lock_path = tmp_path / "state.json", tmp_path / "relay.lock"
    code = service_runner.managed_main([
        "--managed", "--service", "relay-demo", "--state-file", str(state_path),
        "--lock-file", str(lock_path), "--wait-port", "1234", "--", "unused"])
    state = json.loads(state_path.read_bytes())
    assert state["pid"] is None and state["stopped_at"]
    assert state["servicehost_pid"] == "456" and state["servicehost_instance_id"] == "fixture"
    assert state["supervisor_pid"] and state["parent_pid"]
    if signal_during_wait:
        assert (code, state["state"], state["error_summary"]) == (0, "stopped", None)
    else:
        assert (code, state["state"]) == (75, "waiting_dependency")
        assert "1234" in state["error_summary"]
    with lock_path.open("a+") as lock:
        service_runner.fcntl.flock(lock, service_runner.fcntl.LOCK_EX | service_runner.fcntl.LOCK_NB)


def test_poll_skips_a_held_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(cot_poll_live.CotStore, "from_manifest_sha", Mock(return_value=object()))
    with cot_poll_live._nonblocking_file_lock(tmp_path / ".poll.lock"):
        assert cot_poll_live.poll_once(tmp_path, "unused", tmp_path) == {
            "skipped": "another COT poll instance is active"}


@pytest.mark.parametrize("lock_errno", [13, 36])
def test_poll_preserves_windows_lock_contention_result(tmp_path, monkeypatch, lock_errno):
    lock = MagicMock()
    lock.__enter__.side_effect = OSError(lock_errno, "lock unavailable")
    monkeypatch.setattr(cot_poll_live, "_nonblocking_file_lock", Mock(return_value=lock))
    monkeypatch.setattr(cot_poll_live.CotStore, "from_manifest_sha", Mock(return_value=object()))
    assert cot_poll_live.poll_once(tmp_path, "unused", tmp_path) == {
        "skipped": "another COT poll instance is active"}


@pytest.mark.parametrize("error", [
    PermissionError(errno.EACCES, "denied"), BlockingIOError(errno.EAGAIN, "unavailable"),
    OSError(36, "filesystem error"),
])
def test_poll_propagates_store_failures_and_releases_lock(tmp_path, monkeypatch, error):
    monkeypatch.setattr(cot_poll_live.CotStore, "from_manifest_sha", Mock(return_value=object()))
    monkeypatch.setattr(cot_poll_live, "CotLiveStore", Mock(side_effect=error))
    with pytest.raises(OSError) as caught:
        cot_poll_live.poll_once(tmp_path, "unused", tmp_path)
    assert caught.value is error
    with cot_poll_live._nonblocking_file_lock(tmp_path / ".poll.lock"):
        pass


def test_poll_cannot_open_lock_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cot_poll_live.CotStore, "from_manifest_sha", Mock(return_value=object()))
    error = PermissionError(errno.EACCES, "cannot open lock file", str(tmp_path / ".poll.lock"))
    monkeypatch.setattr(Path, "open", Mock(side_effect=error))
    with pytest.raises(PermissionError) as caught:
        cot_poll_live.poll_once(tmp_path, "unused", tmp_path)
    assert caught.value is error


@pytest.fixture
def weekly(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import cot_capture_weekly_range as module

    day = "2024-01-02"
    index_raw = b'<a href="cot010224.html">2</a>'
    weekly_url = urljoin(module.INDEX_URL, "cot010224.html")
    report_url = "https://www.cftc.gov/dea/futures/deacmelf010224.htm"
    weekly_raw = f'<h1>Historical Viewable - 01/02/2024</h1><a href="{report_url}">CME</a>'.encode()
    report_raw = (b"EURO FX - CHICAGO MERCANTILE EXCHANGE Code-099741\n"
                  b"Commitments of Traders - Futures Only, January 2, 2024\n"
                  b"All : 1000 10 20 5 30 40 45 65 55 35\nUpdated January 5, 2024\n" + b" " * 1000)
    columns = ["As of Date in Form YYYY-MM-DD", "CFTC Contract Market Code", "Open Interest (All)",
               "Noncommercial Positions-Long (All)", "Noncommercial Positions-Short (All)",
               "Noncommercial Positions-Spreading (All)", "Commercial Positions-Long (All)",
               "Commercial Positions-Short (All)", "Nonreportable Positions-Long (All)",
               "Nonreportable Positions-Short (All)"]
    with zipfile.ZipFile(tmp_path / "deacot2024.zip", "w") as archive:
        archive.writestr("annual.txt", ",".join(columns) + f"\n{day},099741,1000,10,20,5,30,40,55,35\n")
    bodies = {module.INDEX_URL: index_raw, weekly_url: weekly_raw, report_url: report_raw}
    calls = []
    redirects = {}

    def fetch(url, **_kwargs):
        calls.append(url)
        return bodies[url], redirects.get(url, url), f"2024-01-06T00:00:{len(calls):02}Z"

    monkeypatch.setattr(module, "fetch", fetch)
    monkeypatch.setattr(module, "ARCHIVES", {"legacy_futures_only": module.ARCHIVES["legacy_futures_only"]})
    monkeypatch.setattr(module, "FAMILIES", (("legacy", "futures_only", "deacmelf"),))
    root = tmp_path / "captures"
    return SimpleNamespace(
        run=lambda: module.capture_range(tmp_path, root, 2024, 2024, workers=1),
        root=root, archives=tmp_path, calls=calls, urls=list(bodies), report_raw=report_raw,
        bodies=bodies, redirects=redirects,
        index_prefix=f"cot010224-{module.sha(index_raw)[:16]}-")


@pytest.mark.parametrize("level", ["index", "report"])
def test_weekly_capture_continues_past_invalid_candidates(weekly, level):
    if level == "index":
        directory, prefix = weekly.root / "indexes", weekly.index_prefix
    else:
        directory, prefix = weekly.root / "2024/futures", "deacmelf010224-wabc-r"
    directory.mkdir(parents=True)
    (directory / f"{prefix}1.json").write_bytes(b"{")
    (directory / f"{prefix}2.json").write_bytes(b"{}")
    (directory / f"{prefix}3.json").write_bytes(b"[]")
    (directory / f"{prefix}3.htm").write_bytes(b"unexpected receipt shape")

    result = weekly.run()
    assert result["gaps"] == [] and result["captured_report_pages"] == 1
    assert weekly.calls == weekly.urls
    assert Path(result["reports"][0]["path"]).read_bytes() == weekly.report_raw


def test_weekly_capture_reuses_original_receipts_on_new_fetch_time(weekly):
    first = weekly.run()
    original = {p: p.read_bytes() for p in weekly.root.rglob("*.json")
                if not p.name.startswith("capture-summary-")}
    second = weekly.run()
    assert weekly.calls == weekly.urls + weekly.urls[:1]
    assert second["reports"] == [{**first["reports"][0], "cached": True}]
    assert {p: p.read_bytes() for p in weekly.root.rglob("*.json")
            if not p.name.startswith("capture-summary-")} == original


@pytest.mark.parametrize("damage", ["wrong_weekly_title", "missing_report_reference", "unrelated_weekly_url"])
def test_weekly_capture_refetches_only_the_unusable_evidence(weekly, damage):
    from scripts.cot_import_official_weekly import import_root

    first = weekly.run()
    if damage == "wrong_weekly_title":
        path = next((weekly.root / "indexes").glob(weekly.index_prefix + "*.htm"))
        receipt = json.loads(path.with_suffix(".json").read_bytes())
        raw = b"<h1>Historical Viewable - 12/26/2023</h1>"
        path.write_bytes(raw)
        receipt.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        refetched = weekly.urls[1]
    else:
        path = Path(first["reports"][0]["path"])
        receipt = json.loads(path.with_suffix(".json").read_bytes())
        if damage == "unrelated_weekly_url":
            receipt["weekly_index_url"] = "https://www.cftc.gov/unrelated.html"
        else:
            del receipt["historical_index_sha256"]
        refetched = weekly.urls[2]
    path.with_suffix(".json").write_text(json.dumps(receipt))

    assert weekly.run()["captured_report_pages"] == 1
    assert weekly.calls == weekly.urls + [weekly.urls[0], refetched]
    imported = import_root(weekly.root, weekly.archives, start_year=2024, end_year=2024)
    assert len(imported["availability"]) == 1


@pytest.mark.parametrize("missing_html", [False, True])
def test_weekly_capture_and_import_recover_a_broken_canonical_pair(weekly, missing_html):
    from scripts.cot_import_official_weekly import import_root

    first = weekly.run()
    report = Path(first["reports"][0]["path"])
    receipt = report.with_suffix(".json")
    if missing_html:
        report.unlink()
    else:
        receipt.write_bytes(b"{")
    old_receipt = receipt.read_bytes()
    second = weekly.run()
    assert second["gaps"] == [] and second["captured_report_pages"] == 1
    assert weekly.calls == weekly.urls + [weekly.urls[0], weekly.urls[2]]
    recovered = Path(second["reports"][0]["path"])
    assert recovered.read_bytes() == weekly.report_raw
    assert json.loads(recovered.with_suffix(".json").read_bytes())["source_url"] == weekly.urls[2]
    assert receipt.read_bytes() == old_receipt
    imported = import_root(weekly.root, weekly.archives, start_year=2024, end_year=2024)
    assert len(imported["availability"]) == 1
    assert imported["availability"][0]["evidence_file"] == str(recovered.relative_to(weekly.root))
    again = weekly.run()
    assert weekly.calls[-2:] == [weekly.urls[2], weekly.urls[0]]
    assert again["reports"] == [{**second["reports"][0], "cached": True}]


def test_import_isolates_bad_index_and_report_receipts(weekly):
    from scripts.cot_import_official_weekly import import_root

    first = weekly.run()
    report = Path(first["reports"][0]["path"])
    invalid_report = report.with_name("deacmelf-broken.htm")
    invalid_report.write_bytes(weekly.report_raw)
    invalid_report.with_suffix(".json").write_bytes(b"{")
    for path in list((weekly.root / "indexes").glob("*.htm")):
        invalid = path.with_name(path.name.split("-")[0] + "-0000.htm")
        invalid.write_bytes(path.read_bytes())
        invalid.with_suffix(".json").write_bytes(b"[]")
    imported = import_root(weekly.root, weekly.archives, start_year=2024, end_year=2024)
    assert len(imported["availability"]) == 1
    assert imported["availability"][0]["evidence_file"] == str(report.relative_to(weekly.root))
    assert [row["file"] for row in imported["rejected"]] == [str(invalid_report.relative_to(weekly.root))]
    assert len(imported["index_sources"]) == 2


def test_incomplete_index_chain_cannot_authorize_an_import(weekly):
    from scripts.cot_import_official_weekly import import_root

    weekly.run()
    index_pair = next((weekly.root / "indexes").glob(weekly.index_prefix + "*.htm"))
    index_pair.write_bytes(b"damaged")
    imported = import_root(weekly.root, weekly.archives, start_year=2024, end_year=2024)
    assert imported["availability"] == [] and imported["proofs"] == []
    assert "index page/receipt is absent or mismatched" in imported["rejected"][0]["reason"]
    assert [row["role"] for row in imported["index_sources"]] == ["official_historical_index"]


@pytest.mark.parametrize("break_parent", [False, True])
def test_weekly_redirect_and_index_rollover_require_a_verified_chain(weekly, break_parent):
    from scripts.cot_import_official_weekly import import_root

    index, dated, report = weekly.urls
    weekly.redirects[dated] = "https://www.cftc.gov/archives/cot010224.htm"
    first = weekly.run()
    original = Path(first["reports"][0]["path"]).with_suffix(".json")
    old_bytes = original.read_bytes()
    assert len(import_root(weekly.root, weekly.archives, start_year=2024, end_year=2024)["availability"]) == 1
    if break_parent:
        next((weekly.root / "indexes").glob("historical-viewable-index-*.htm")).unlink()
    weekly.bodies[index] += b'<a href="cot010924.html">9</a>'
    weekly.redirects[dated] = "https://www.cftc.gov/new/cot010224.htm"
    second = weekly.run()
    assert weekly.calls == weekly.urls + [index, dated] + ([report] if break_parent else [])
    assert second["reports"][0].get("cached", False) == (not break_parent)
    assert original.read_bytes() == old_bytes
    imported = import_root(weekly.root, weekly.archives, start_year=2024, end_year=2024)
    assert len(imported["availability"]) == 1
    assert imported["availability"][0]["evidence_file"] == str(
        Path(second["reports"][0]["path"]).relative_to(weekly.root))
