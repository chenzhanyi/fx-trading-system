import hashlib

import pandas as pd

from fx.bridge.livestore import LiveStore
from fx.shadow.journal import Journal
import scripts.check_home_recovery as check


def test_read_only_checklist_does_not_write_live_or_ledger(tmp_path, monkeypatch):
    root = tmp_path / "shadow"
    directory = root / "demo-pipe"
    journal = Journal(directory)
    journal.create({"id": "demo-pipe", "source": "fxcm-usddemo02", "symbol": "EURUSD",
                    "timeframe": "M1"}, b"strategy")
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    live_marker = live_dir / "keep.txt"
    live_marker.write_text("unchanged")
    before_db = hashlib.sha256(journal.path.read_bytes()).hexdigest()
    before_live = hashlib.sha256(live_marker.read_bytes()).hexdigest()
    monkeypatch.setattr(check, "journals", lambda _: [journal])
    monkeypatch.setattr(check, "reconcile", lambda *args: {"passed": True, "checks": {}})
    monkeypatch.setattr(LiveStore, "read", lambda *_args, **_kwargs: pd.DataFrame({"time": []}))

    report = check.build_report({}, root, live_dir)

    assert report["read_only"] is True
    assert report["pipelines"][0]["market_coverage"]["status"] == "needs_review"
    assert hashlib.sha256(journal.path.read_bytes()).hexdigest() == before_db
    assert hashlib.sha256(live_marker.read_bytes()).hexdigest() == before_live
    assert list(live_dir.iterdir()) == [live_marker]
