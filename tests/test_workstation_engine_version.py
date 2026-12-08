"""工作站客戶端顯示的版本要帶後端代碼指紋：遠程更新只換後端代碼，固定的 VERSION 看不出有沒有更新。"""
from pathlib import Path

import fx.workstation as ws
from fx.stratgen.freeze import DEP_FILES, deps_sha256


def test_engine_files_match_freeze_dep_files():
    assert list(ws.ENGINE_FILES) == list(DEP_FILES)


def test_engine_sha256_equals_controller_fingerprint():
    assert ws.engine_sha256() == deps_sha256()["combined"]


def test_status_version_carries_engine(tmp_path):
    status = ws.status(tmp_path / "root")
    assert status["engine_sha256"] == deps_sha256()["combined"]
    assert status["backend_sha256"] == ws.backend_sha256()
    assert status["version"] == f"{ws.VERSION} · 代碼 {status['backend_sha256'][:8]}"


def _tree(tmp_path):
    for f in (*ws.ENGINE_FILES, "src/fx/shadow/worker.py"):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("x = 1\n", encoding="utf-8")


def test_version_changes_when_any_backend_file_changes(tmp_path):
    _tree(tmp_path)
    before, engine = ws.version_text(tmp_path), ws.engine_sha256(tmp_path)
    (tmp_path / "src/fx/shadow/worker.py").write_text("x = 22\n", encoding="utf-8")   # 非引擎檔
    after = ws.version_text(tmp_path)
    assert before != after and after.startswith(ws.VERSION + " · 代碼 ")
    assert ws.engine_sha256(tmp_path) == engine


def test_version_changes_when_a_backend_file_is_added(tmp_path):
    _tree(tmp_path)
    before = ws.version_text(tmp_path)
    (tmp_path / "src/fx/new_module.py").write_text("", encoding="utf-8")
    assert ws.version_text(tmp_path) != before


def test_engine_fingerprint_changes_with_engine_file(tmp_path):
    _tree(tmp_path)
    before = ws.engine_sha256(tmp_path)
    (tmp_path / ws.ENGINE_FILES[2]).write_text("x = 22\n", encoding="utf-8")
    assert ws.engine_sha256(tmp_path) != before


def test_missing_engine_files_fall_back_to_plain_version(tmp_path):
    assert ws.engine_sha256(tmp_path) is None
    assert ws.backend_sha256(tmp_path) is None
    assert ws.version_text(tmp_path) == ws.VERSION
