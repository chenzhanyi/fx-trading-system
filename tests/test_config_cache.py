"""config._load 按檔案身分快取：內容一改就讀到新值；回傳值互不共享。"""
import os

from fx.data import config


def _point_at(tmp_path, monkeypatch, text):
    (tmp_path / "x.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "_CACHE", {})


def test_change_is_seen_even_with_same_size_and_mtime(tmp_path, monkeypatch):
    _point_at(tmp_path, monkeypatch, "a: 1\n")
    assert config._load("x.yaml") == {"a": 1}
    p = tmp_path / "x.yaml"
    st = p.stat()
    # 原子替換（新 inode），大小和修改時間刻意不變
    tmp = tmp_path / "x.new"
    tmp.write_text("a: 2\n", encoding="utf-8")
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, p)
    assert config._load("x.yaml") == {"a": 2}


def test_in_place_edit_is_seen(tmp_path, monkeypatch):
    _point_at(tmp_path, monkeypatch, "a: 1\n")
    assert config._load("x.yaml") == {"a": 1}
    p = tmp_path / "x.yaml"
    st = p.stat()
    p.write_text("a: 10\n", encoding="utf-8")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert config._load("x.yaml") == {"a": 10}


def test_returned_values_are_independent(tmp_path, monkeypatch):
    _point_at(tmp_path, monkeypatch, "a: {b: [1, 2]}\n")
    first = config._load("x.yaml")
    first["a"]["b"].append(3)
    first["new"] = True
    assert config._load("x.yaml") == {"a": {"b": [1, 2]}}


def test_empty_file_is_empty_dict(tmp_path, monkeypatch):
    _point_at(tmp_path, monkeypatch, "")
    assert config._load("x.yaml") == {}
    assert config._load("x.yaml") == {}


def test_unchanged_file_is_parsed_once(tmp_path, monkeypatch):
    _point_at(tmp_path, monkeypatch, "a: 1\n")
    calls = []
    real = config.yaml.safe_load
    monkeypatch.setattr(config.yaml, "safe_load", lambda f: calls.append(1) or real(f))
    for _ in range(5):
        assert config._load("x.yaml") == {"a": 1}
    assert len(calls) == 1
