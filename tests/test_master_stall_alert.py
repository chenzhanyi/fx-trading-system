"""主 K 線卡住的警示（2026-12-14 開市驗收實例）：來源有新根而主 K 線前沿不動 ⟹ 影子行標「注意」。"""
import json
import shutil
from pathlib import Path

import pytest

from fx.operations import manager_snapshot as ms

ROOT = Path(__file__).resolve().parents[1]


def _setup(tmp_path, frontier, serve=True, reason="缺這一分鐘，等待確認無報價：fxcm-usdreal03（passed）"):
    (tmp_path / "config").mkdir()
    text = (ROOT / "config" / "master_bars.yaml").read_text(encoding="utf-8")
    if not serve:
        text = text.replace("EURUSD: true", "EURUSD: false")
    (tmp_path / "config" / "master_bars.yaml").write_text(text, encoding="utf-8")
    d = tmp_path / "data" / "master" / "EURUSD"
    d.mkdir(parents=True)
    (d / "status.json").write_text(json.dumps({
        "frontier": frontier, "waiting": {"minute": frontier, "reason": reason}}, ensure_ascii=False),
        encoding="utf-8")


def _sources(last_bar):
    return {"fxcm-usdreal03": {"symbols": {"EURUSD": {"last_bar": last_bar}}}}


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    monkeypatch.setattr(ms, "system_settings", lambda: {})
    monkeypatch.delenv("FX_MASTER_DIR", raising=False)


def test_stalled_master_marks_shadow_attention(tmp_path):
    _setup(tmp_path, "2026-12-11T21:43:00+00:00")
    row = {"id": "shadow", "detail": "運行中"}
    ms._note_master_stall(row, tmp_path, _sources("2026-12-13T23:36:00+00:00"))
    assert row["problem_level"] == "attention"
    assert "主 K 線 EURUSD 停在" in row["error_summary"]
    assert "等待確認無報價" in row["error_summary"]
    assert row["detail"].startswith("運行中；主 K 線 EURUSD")


@pytest.mark.parametrize("frontier,last", [
    ("2026-12-11T21:43:00+00:00", "2026-12-11T21:43:00+00:00"),   # 週五來源停送／週末：兩者一起停
    ("2026-12-13T23:30:00+00:00", "2026-12-13T23:39:00+00:00"),   # 落後 9 分鐘：還在容忍內
    ("2026-12-13T23:30:00+00:00", None),                          # 讀不到來源
])
def test_no_alert_when_source_also_quiet_or_within_tolerance(tmp_path, frontier, last):
    _setup(tmp_path, frontier)
    row = {"id": "shadow"}
    ms._note_master_stall(row, tmp_path, _sources(last) if last else {})
    assert "problem_level" not in row and "error_summary" not in row


def test_unserved_symbol_is_not_checked(tmp_path):
    _setup(tmp_path, "2026-12-11T21:43:00+00:00", serve=False)
    row = {"id": "shadow"}
    ms._note_master_stall(row, tmp_path, _sources("2026-12-13T23:36:00+00:00"))
    assert "problem_level" not in row


def test_receipts_wire_master_stall_into_shadow_row(tmp_path, monkeypatch):
    _setup(tmp_path, "2026-12-11T21:43:00+00:00")
    bridge = tmp_path / ".cache" / "bridge"
    bridge.mkdir(parents=True)
    (bridge / "status.json").write_text(json.dumps({"sources": _sources("2026-12-13T23:36:00+00:00")}),
                                        encoding="utf-8")
    rows = [{"id": "shadow", "state": "ready"}]
    ms._attach_success_receipts(tmp_path, rows, {})
    assert rows[0]["problem_level"] == "attention"
    assert "主 K 線 EURUSD" in rows[0]["error_summary"]


def test_shadow_loop_advances_served_master_even_without_mac_readers():
    """黃金影子全搬到工作站後 Mac 上沒有讀者：影子循環仍要推進服務中的品種，否則停滯告警誤報。"""
    from fx.shadow.cli import _advance_served_master

    class Live:
        def __init__(self, serve):
            self.policy = {"serve": serve}
            self.builder = object()
            self.built = []

        def _build(self, symbol):
            self.built.append(symbol)

    live = Live({"EURUSD": True, "XAUUSD": True})
    assert _advance_served_master(live) == ["EURUSD", "XAUUSD"] and live.built == ["EURUSD", "XAUUSD"]
    off = Live({"EURUSD": True, "XAUUSD": False})
    assert _advance_served_master(off) == ["EURUSD"]
    plain = Live({"EURUSD": True}); plain.builder = None
    assert _advance_served_master(plain) == [] and plain.built == []
    assert _advance_served_master(object()) == []
