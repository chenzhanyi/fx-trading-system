"""Generating a new implementation stamps its engine without changing Python behaviour."""
import ast
import codecs

import pytest

from fx.genflow.flow import COPY_MAX, _safe_copy_text
from fx.stratgen.engine_stamp import read_generation_engine, stamp_generated_source


def test_regeneration_replaces_only_standalone_marker_comments_and_preserves_bytes(tmp_path):
    old, new = "a" * 64, "b" * 64
    prefix = "# fx-generated-engine-sha256: "
    text = (f'"""說明\r\n{prefix}{old}\r\n"""\r\n'
            f'# 原註解\r\n  {prefix}<placeholder>\r\n'
            f'answer = 42  # 內嵌註解\r\n{prefix}{old}\r\n')
    original = codecs.BOM_UTF8 + text.encode()
    stamped = stamp_generated_source(original, new)
    expected = text.replace(f"  {prefix}<placeholder>", "").removesuffix(f"{prefix}{old}\r\n")
    assert stamped == codecs.BOM_UTF8 + (expected + prefix + new + "\r\n").encode()
    assert stamp_generated_source(stamped, new) == stamped
    assert ast.dump(ast.parse(original)) == ast.dump(ast.parse(stamped))
    path = tmp_path / "strategy.py"
    path.write_bytes(stamped)
    assert read_generation_engine(path) == new


@pytest.mark.parametrize("value", [
    b"# no generation receipt\n",
    b"v = 1  # fx-generated-engine-sha256: " + b"a" * 64 + b"\n",
    b"v = '''\n# fx-generated-engine-sha256: " + b"a" * 64 + b"\n'''\n",
    b"# fx-generated-engine-sha256: " + b"A" * 64 + b"\n",
    b"# fx-generated-engine-sha256: " + b"a" * 63 + b"\n",
])
def test_reader_requires_canonical_footer_and_never_changes_existing_files(tmp_path, value):
    path = tmp_path / "strategy.py"
    assert read_generation_engine(path) is None
    path.write_bytes(value)
    assert read_generation_engine(path) is None
    assert path.read_bytes() == value


def test_only_newly_delivered_source_is_stamped(tmp_path, monkeypatch):
    src, dst = tmp_path / "model.py", tmp_path / "strategy.py"
    old = b"# previous source\nclass Strategy: pass"
    src.write_bytes(old)
    dst.write_bytes(old)
    calls = []
    def deps():
        calls.append(True)
        return {"combined": "1" * 64}
    monkeypatch.setattr("fx.stratgen.freeze.deps_sha256", deps)
    assert _safe_copy_text(src, dst, generated_impl=True)
    assert not calls and dst.read_bytes() == old
    new = old.replace(b"pass", b"name = 'updated'")
    src.write_bytes(new)
    assert _safe_copy_text(src, dst, generated_impl=True)
    assert len(calls) == 1 and read_generation_engine(dst) == "1" * 64
    assert dst.read_bytes().startswith(new + b"\n# ")
    assert ast.dump(ast.parse(dst.read_bytes())) == ast.dump(ast.parse(new))


def test_invalid_trailing_continuation_is_still_rejected_by_python():
    source = b"setting = 1" + bytes([92]) + b"\n"
    stamped = stamp_generated_source(source, "a" * 64)
    with pytest.raises(SyntaxError):
        ast.parse(stamped)


def test_generated_footer_respects_copy_limit_without_overwriting_existing_implementation(tmp_path):
    src, dst = tmp_path / "generated.py", tmp_path / "strategy.py"
    src.write_bytes(b"#" + b"x" * (COPY_MAX - 1))
    old = b"DEFAULTS = {}\n"
    dst.write_bytes(old)
    assert not _safe_copy_text(src, dst, generated_impl=True)
    assert dst.read_bytes() == old
