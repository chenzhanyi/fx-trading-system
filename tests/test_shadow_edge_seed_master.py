"""seed 時把主 K 線庫帶到工作站（每品種一次、帶鎖快照、不帶 .lock）。"""
import shutil
import zipfile
from pathlib import Path

import pytest

from fx.shadow import edge_cmd


class FakeRemote(edge_cmd.Remote):
    def __init__(self, root: Path):
        self.root = root
        self.uploads = []

    def _p(self, rel):
        return self.root / rel

    def exists(self, rel):
        return self._p(rel).exists()

    def mkdir(self, rel):
        self._p(rel).mkdir(parents=True, exist_ok=True)

    def upload(self, local, rel):
        self.uploads.append(rel)
        self._p(rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, self._p(rel))

    def sha256(self, rel):
        return edge_cmd._sha256_file(self._p(rel)) if self._p(rel).is_file() else None

    def extract_zip(self, rel_zip, rel_dest):
        with zipfile.ZipFile(self._p(rel_zip)) as zf:
            zf.extractall(self._p(rel_dest))
        self._p(rel_zip).unlink()


def _policy(tmp_path, *, serve):
    p = tmp_path / "master_bars.yaml"
    src = Path(__file__).resolve().parents[1] / "config" / "master_bars.yaml"
    text = src.read_text(encoding="utf-8")
    if not serve:
        text = (text.replace("EURUSD: true", "EURUSD: false").replace("XAUUSD: true", "XAUUSD: false")
                .replace("build_in_readers: true", "build_in_readers: false"))
    p.write_text(text, encoding="utf-8")
    return p


def _master(tmp_path):
    m = tmp_path / "master"
    for sym in ("EURUSD", "XAUUSD"):
        d = m / sym / "m1" / "day"
        d.mkdir(parents=True)
        (d / "2026-12-11.parquet").write_bytes(b"pq-" + sym.encode())
        (m / sym / "status.json").write_text('{"frontier":"x"}')
        (m / sym / ".lock").write_text("")
        (m / sym / "x.tmp").write_text("partial")
    return m


def test_seed_master_copies_each_symbol_once(tmp_path):
    remote = FakeRemote(tmp_path / "ws")
    m = _master(tmp_path)
    sent = edge_cmd.seed_master(remote, master_root=m, policy_path=_policy(tmp_path, serve=True), out=lambda *_: None)
    assert sent == ["EURUSD", "XAUUSD"]
    got = tmp_path / "ws" / ".edge" / "master" / "EURUSD"
    assert (got / "m1" / "day" / "2026-12-11.parquet").read_bytes() == b"pq-EURUSD"
    assert (got / "status.json").is_file()
    assert not (got / ".lock").exists() and not (got / "x.tmp").exists()
    assert not list((tmp_path / "ws" / ".edge" / "master").glob("_seed-*.zip"))
    # 已有就不再帶
    again = edge_cmd.seed_master(remote, master_root=m, policy_path=_policy(tmp_path, serve=True), out=lambda *_: None)
    assert again == [] and len(remote.uploads) == 2


def test_seed_master_skipped_when_master_unused(tmp_path):
    remote = FakeRemote(tmp_path / "ws")
    sent = edge_cmd.seed_master(remote, master_root=_master(tmp_path), policy_path=_policy(tmp_path, serve=False),
                                out=lambda *_: None)
    assert sent == [] and remote.uploads == []


def test_seed_master_sha_mismatch_raises(tmp_path):
    remote = FakeRemote(tmp_path / "ws")
    remote.sha256 = lambda rel: "0" * 64
    with pytest.raises(RuntimeError, match="sha256"):
        edge_cmd.seed_master(remote, master_root=_master(tmp_path), policy_path=_policy(tmp_path, serve=True),
                             out=lambda *_: None)
