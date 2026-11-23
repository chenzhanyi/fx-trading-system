"""2026-11-23：已生成但來源證據不足的想法退回「未生成」，舊代號不再重用。"""
from fx.inbox.store import Store


def test_release_import_clears_record_and_keeps_old_code_taken(tmp_path):
    st = Store(tmp_path / "_收件庫.json")
    code = st.assign_code("VID:I01", set())
    st.record_import("VID:I01", code=code, fingerprint="fp", plan="p1", source_path="a.md")
    st.add_screen(code)
    assert st.release_import("VID:I01", reason="r", archive="x.tar.gz") == code
    rec = st.read()["ideas"]["VID:I01"]
    assert "code" not in rec and "imported_at" not in rec and rec["released"][0]["code"] == code
    assert code not in st.read()["screen_list"]
    assert code in st.taken_codes()
    new = st.assign_code("VID:I01", set())
    assert new != code
    assert st.release_import("NOPE:I01", reason="r", archive="x") is None
