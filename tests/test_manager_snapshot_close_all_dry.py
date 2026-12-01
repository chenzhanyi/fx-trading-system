"""選單列：總開關關時確認的「全部平倉」只在全停仍生效時算故障；resume 之後不再常駐亮紅。"""
import json

from fx.operations import manager_snapshot as ms


def _row(tmp_path, monkeypatch, status):
    monkeypatch.setenv("FX_LIVE_GATEWAY_DIR", str(tmp_path))
    (tmp_path / "status.json").write_text(json.dumps(status), encoding="utf-8")
    row = {"id": "order-gateway", "state": "ready"}
    ms._enrich_order(row)
    return row


def _texts(row):
    return json.dumps(row, ensure_ascii=False)


DRY = {"close_all": {"last": {"id": 1, "dry": True}, "in_progress": []}}


def test_dry_close_all_flagged_while_halted(tmp_path, monkeypatch):
    row = _row(tmp_path, monkeypatch, {**DRY, "halt": {"reason": "全部平倉：選單列", "source": "close_all"}})
    assert "只記下將平的票據" in _texts(row)


def test_dry_close_all_not_flagged_after_resume(tmp_path, monkeypatch):
    row = _row(tmp_path, monkeypatch, {**DRY, "halt": None})
    assert "只記下將平的票據" not in _texts(row)
