from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pytest

from fx.risk.store import Store, encode
from fx.web.api import ApiError
from fx.web.risk_view import risk_account
from fx.web.server import Handler


NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def settings(path, enabled=True):
    return {"risk_account": {"enabled": enabled, "database": str(path), "version": 7,
                             "stale_minutes": 3}}


def account_db(path, *, event_ns=NOW.timestamp() * 1e9, decisions=True):
    store = Store(path, protected_roots=())
    with store.transaction() as db:
        state = {"config_hash": "h7", "config": {"version": 7}, "equity": 10000.0,
                 "realized_equity": 10000.0, "peak_equity": 10200.0, "day_start_equity": 9900.0,
                 "positions": {"x": {"risk_usd": 50}}, "orders": {}, "ready": True}
        for key, value in state.items():
            db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, encode(value)))
        db.execute("INSERT INTO account_events(at_ns,kind,payload,input_hash) VALUES(?,?,?,?)",
                   (int(event_ns), "source_observation", "[]", "obs-hash"))
        db.execute("INSERT INTO market_bars VALUES(?,?,?,?,?)",
                   ("alpha", int(event_ns), int(event_ns), encode({"bid": 1.1, "ask": 1.2}), "quote-hash"))
        if decisions:
            payload = {"accepted": False, "reason": "total_open_risk", "reasons": ["total_open_risk"],
                       "market": {"bid": 1.1, "ask": 1.2, "reliable": True},
                       "affected_quotes": [], "risk_usd": 25.0}
            db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("d-1", "alpha", "s-1", int(event_ns), "h7", "input-1", encode({"equity": 10000}),
                        encode({"equity": 10000, "open_risk_usd": 75}), "total_open_risk",
                        encode(["total_open_risk", "max_positions"]), "acknowledged", encode(payload)))
            db.execute("INSERT INTO reservations VALUES(?,?,?,?,?,?)",
                       ("d-1", "alpha", "s-1", "released", encode({"lots": 0.1}), int(event_ns)))
            db.execute("INSERT INTO reservations VALUES(?,?,?,?,?,?)",
                       ("d-open", "alpha", "s-2", "open", encode({"lots": 0.2, "symbol": "EURUSD"}),
                        int(event_ns - 3_600 * 1e9)))
            db.execute("INSERT INTO reservations VALUES(?,?,?,?,?,?)",
                       ("d-unknown", "alpha", "s-3", "unknown", encode({"lots": 0.3}), int(event_ns)))
    return path


def test_disabled_does_not_open_or_create_database(tmp_path):
    path = tmp_path / "absent.sqlite3"
    code, data = risk_account(settings(path, False), now=NOW)
    assert code == 200 and data["account"]["label"] == "已合併但停用"
    assert not path.exists()


def test_enabled_missing_and_empty_account_have_no_data_label(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    code, data = risk_account(settings(missing), now=NOW)
    assert code == 200 and data["account"]["label"] == "尚無模擬資料"
    assert not missing.exists()
    empty = Store(tmp_path / "empty.sqlite3", protected_roots=()).path
    code, data = risk_account(settings(empty), now=NOW)
    assert data["account"]["label"] == "尚無模擬資料"


def test_stale_normal_paging_and_historical_detail(tmp_path):
    path = account_db(tmp_path / "account.sqlite3")
    code, data = risk_account(settings(path), now=NOW, page=1, page_size=1)
    assert code == 200
    assert data["account"]["label"] == "正常"
    assert {"entity_id", "state", "label", "reason_code", "as_of", "stale",
            "freshness_age_seconds", "owner", "next_action"} <= set(data["account"])
    row = data["decisions"]["items"][0]
    assert row["actual"] == "未留證" and row["limit"] == "未留證"
    assert row["first_reason"] == "total_open_risk"
    assert row["first_reason_label"] == "未平倉止損風險合計超限"
    assert row["reasons"] == ["total_open_risk", "max_positions"]
    assert row["reason_labels"] == ["未平倉止損風險合計超限", "超過最大持倉數"]
    assert row["input_hash"] == "input-1"
    assert row["config_version"] == 7
    assert data["snapshot"]["equity"] == 10000
    assert set(data["snapshot"]["current_reservations"]) == {"d-open"}
    assert set(data["snapshot"]["historical_reservations"]) == {"d-1", "d-unknown"}
    code, detail = risk_account(settings(path), now=NOW, decision_id="d-1")
    assert code == 200
    assert detail["decision"]["market_quote"] == {"bid": 1.1, "ask": 1.2, "reliable": True}
    assert detail["decision"]["reservation"]["state"] == "released"
    assert detail["decision"]["pre_risk"]["equity"] == 10000
    code, missing = risk_account(settings(path), now=NOW, decision_id="unknown")
    assert code == 404
    earlier = datetime(2026, 11, 27, 12, 5, tzinfo=timezone.utc)
    _, stale = risk_account(settings(path), now=earlier)
    assert stale["account"]["label"] == "資料過舊"
    assert stale["snapshot"]["current_reservations"] == {}
    assert stale["snapshot"]["historical_reservations"]["d-open"]["state"] == "open"
    future = datetime(2026, 11, 27, 11, 55, tzinfo=timezone.utc)
    _, skewed = risk_account(settings(path), now=future)
    assert skewed["account"]["state"] == "unknown"


def test_explicit_amount_pair_only_and_read_preserves_original_file(tmp_path):
    path = account_db(tmp_path / "account.sqlite3")
    before_bytes = path.read_bytes()
    before_mtime = path.stat().st_mtime_ns
    _, detail = risk_account(settings(path), now=NOW, decision_id="d-1")
    assert path.read_bytes() == before_bytes
    assert path.stat().st_mtime_ns == before_mtime
    assert detail["decision"]["actual"] == "未留證"
    assert detail["decision"]["limit"] == "未留證"


def test_api_connection_is_read_only_and_preserves_main_and_sidecars(tmp_path, monkeypatch):
    path = account_db(tmp_path / "account.sqlite3")
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("INSERT INTO account_events(at_ns,kind,payload,input_hash) VALUES(?,?,?,?)",
                   (int((NOW.timestamp() + 1) * 1e9), "operator_control", "{}", "control-hash"))
    writer.commit()
    files = (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm"))
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in files if p.exists()}
    original = sqlite3.connect
    rejected = []

    class ReadProbe:
        def __init__(self, db): self.db = db
        def execute(self, *args, **kwargs): return self.db.execute(*args, **kwargs)
        def close(self):
            with pytest.raises(sqlite3.OperationalError):
                self.db.execute("INSERT INTO account_events(at_ns,kind,payload,input_hash) VALUES(1,'x','{}','x')")
            rejected.append(True)
            self.db.close()

    def connect(database, *args, **kwargs):
        db = original(database, *args, **kwargs)
        return ReadProbe(db) if "mode=ro" in str(database) else db

    monkeypatch.setattr("fx.web.risk_view.sqlite3.connect", connect)
    def no_temp(*a, **k):
        raise AssertionError("risk view must not create temp files")
    monkeypatch.setattr("tempfile.mkdtemp", no_temp)
    monkeypatch.setattr("tempfile.TemporaryDirectory", no_temp)
    read_time = datetime.fromtimestamp(NOW.timestamp() + 2, timezone.utc)
    # Pending WAL frames are merged in memory: the newest commit is visible, nothing is written.
    _, live = risk_account(settings(path), now=read_time)
    assert live["account"]["label"] == "正常"
    assert live["account"]["as_of"] == datetime.fromtimestamp(NOW.timestamp() + 1, timezone.utc).isoformat()
    after = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in files if p.exists()}
    assert after == before
    wal_path = path.with_name(path.name + "-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    writer.close()
    files_now = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in files if p.exists()}
    _, result = risk_account(settings(path), now=read_time)
    assert result["account"]["label"] == "正常"
    assert result["account"]["as_of"] == datetime.fromtimestamp(NOW.timestamp() + 1, timezone.utc).isoformat()
    assert {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in files if p.exists()} == files_now
    assert not path.with_name(path.name + "-shm").exists() or str(path.with_name(path.name + "-shm")) in files_now


def test_persisted_explicit_pair_can_be_reported(tmp_path):
    path = account_db(tmp_path / "account.sqlite3")
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT payload FROM decisions WHERE decision_id='d-1'").fetchone()
        payload = json.loads(row[0])
        payload["evidence"] = {"actual": 75.0, "unit": "USD"}
        db.execute("UPDATE decisions SET payload=? WHERE decision_id='d-1'", (encode(payload),))
    _, partial = risk_account(settings(path), now=NOW, decision_id="d-1")
    assert partial["decision"]["actual"] == "未留證"
    assert partial["decision"]["limit"] == "未留證"
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT payload FROM decisions WHERE decision_id='d-1'").fetchone()
        payload = json.loads(row[0])
        payload["evidence"]["limit"] = 100.0
        db.execute("UPDATE decisions SET payload=? WHERE decision_id='d-1'", (encode(payload),))
    _, detail = risk_account(settings(path), now=NOW, decision_id="d-1")
    assert detail["decision"]["actual"] == {"value": 75.0, "unit": "USD"}
    assert detail["decision"]["limit"] == {"value": 100.0, "unit": "USD"}


def test_handler_route_rejects_write_and_bad_pagination_without_server(tmp_path, monkeypatch):
    handler = object.__new__(Handler)
    assert Handler._is_risk("/api/risk/account/decision/d-1")
    handler.headers = {"Host": "127.0.0.1"}
    handler.path = "/api/risk/account"
    replies = []
    handler._json = lambda status, obj: replies.append((status, obj))
    handler._dispatch("POST")
    assert replies[-1][0] == 405
    with pytest.raises(ApiError) as exc:
        handler._api("GET", "/api/risk/account", {"page": "１２"})
    assert exc.value.status == 400
    monkeypatch.setattr("fx.web.risk_view.data_config.settings", lambda: settings(tmp_path / "x.sqlite3", False))
    code, body = handler._api("GET", "/api/risk/account", {})
    assert code == 200 and body["account"]["label"] == "已合併但停用"


def test_corrupt_wal_reports_busy_without_writing(tmp_path):
    path = account_db(tmp_path / "account.sqlite3")
    wal = path.with_name(path.name + "-wal")
    wal.write_bytes(b"\x37\x7f\x06\x82" + b"\x00" * 60)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    from fx.web import risk_view
    import pytest as _pytest
    # non-empty WAL with an invalid header -> busy (never the older checkpoint)
    with _pytest.raises(risk_view.RiskLedgerBusy):
        risk_view._read_snapshot(path, 1, 25)
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before


def test_corrupt_wal_header_api_reports_busy(tmp_path):
    path = account_db(tmp_path / "account.sqlite3")
    path.with_name(path.name + "-wal").write_bytes(b"\x37\x7f\x06\x82" + b"\x00" * 60)
    _, result = risk_account(settings(path), now=NOW)
    assert result["account"]["state"] == "unknown"
    assert result["account"]["reason_code"] == "RISK_LEDGER_BUSY"


def test_zero_byte_main_file_is_no_data(tmp_path):
    path = tmp_path / "account.sqlite3"
    path.write_bytes(b"")
    _, result = risk_account(settings(path), now=NOW)
    assert result["account"]["label"] == "尚無模擬資料"
    assert path.read_bytes() == b""


def test_deep_paging_uses_memory_temp_store(tmp_path, monkeypatch):
    from fx.web import risk_view
    path = account_db(tmp_path / "account.sqlite3")
    seen = []
    original = risk_view.sqlite3.connect

    class Probe:
        def __init__(self, db): self.db = db
        def execute(self, sql, *a):
            seen.append(sql)
            return self.db.execute(sql, *a)
        def deserialize(self, data): return self.db.deserialize(data)
        def close(self): self.db.close()

    monkeypatch.setattr(risk_view.sqlite3, "connect", lambda *a, **k: Probe(original(*a, **k)))
    risk_view._read_snapshot(path, 41, 100)
    pragmas = [s for s in seen if s.startswith("PRAGMA")]
    assert "PRAGMA temp_store=MEMORY" in pragmas
    assert seen.index("PRAGMA temp_store=MEMORY") < next(i for i, s in enumerate(seen) if s.startswith("SELECT"))


def test_python_without_deserialize_falls_back_to_immutable_read(tmp_path, monkeypatch):
    from fx.web import risk_view
    path = account_db(tmp_path / "account.sqlite3")
    monkeypatch.setattr(risk_view, "_HAS_DESERIALIZE", False)
    # Committed WAL frames cannot be merged without deserialize: busy, never the old checkpoint.
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    _, busy = risk_account(settings(path), now=NOW)
    assert busy["account"]["reason_code"] == "RISK_LEDGER_BUSY"
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    writer.close()
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    _, result = risk_account(settings(path), now=NOW)
    assert result["account"]["reason_code"] in ("RISK_ACCOUNT_CURRENT", "RISK_ACCOUNT_STALE")
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before


def _wal_header(version=3007000, page_size=4096):
    import struct
    from fx.web.risk_view import _wal_checksum
    head = struct.pack(">6I", 0x377F0682, version, page_size, 0, 11, 22)
    c1, c2 = _wal_checksum(head, "<")
    return head + struct.pack(">2I", c1, c2)


@pytest.mark.parametrize("version,page_size", [(1, 4096), (3007000, 128), (3007000, 3000)])
def test_wal_header_with_valid_checksum_but_invalid_fields_is_busy(tmp_path, version, page_size):
    path = account_db(tmp_path / "account.sqlite3")
    path.with_name(path.name + "-wal").write_bytes(_wal_header(version, page_size))
    _, result = risk_account(settings(path), now=NOW)
    assert result["account"]["reason_code"] == "RISK_LEDGER_BUSY"


def test_fallback_busy_when_committed_frame_equals_main_page(tmp_path, monkeypatch):
    import struct
    from fx.web import risk_view
    path = account_db(tmp_path / "account.sqlite3")
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    writer.close()
    main = path.read_bytes()
    page = main[:4096]
    head = _wal_header()
    s0, s1 = struct.unpack(">2I", head[24:32])
    frame_head = struct.pack(">2I", 1, len(main) // 4096)
    s0, s1 = risk_view._wal_checksum(frame_head, "<", s0, s1)
    s0, s1 = risk_view._wal_checksum(page, "<", s0, s1)
    frame = frame_head + struct.pack(">4I", 11, 22, s0, s1) + page
    path.with_name(path.name + "-wal").write_bytes(head + frame)
    info = {}
    assert risk_view._apply_wal(main, head + frame, info) == main and info["committed_frames"]
    monkeypatch.setattr(risk_view, "_HAS_DESERIALIZE", False)
    _, result = risk_account(settings(path), now=NOW)
    assert result["account"]["reason_code"] == "RISK_LEDGER_BUSY"
