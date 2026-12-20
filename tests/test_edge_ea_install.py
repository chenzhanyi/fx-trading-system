import json
from pathlib import Path

from fx.edge import ea_install as ei


def _term(appdata, name, origin, mql=True):
    d = appdata / "MetaQuotes" / "Terminal" / name
    d.mkdir(parents=True)
    (d / "origin.txt").write_bytes(origin.encode("utf-16"))
    if mql:
        (d / "MQL4" / "Experts").mkdir(parents=True)
    return d


def _src(root, files):
    s = root / "ea" / "install"
    s.mkdir(parents=True)
    for n, b in files.items():
        (s / n).write_bytes(b)


def test_copies_allowlisted_to_fxcm_terminal_only(tmp_path):
    root, ad = tmp_path / "edge", tmp_path / "ad"
    fx = _term(ad, "A", r"C:\Program Files (x86)\FXCM MetaTrader 4")
    other = _term(ad, "B", r"C:\Program Files\Other Broker MT4")
    _src(root, {"FxOrderEA.ex4": b"ex4", "FxOrderEA.set": b"set", "Evil.ex4": b"x"})
    r = ei.install_once(root, ad)
    assert (fx / "MQL4/Experts/FxOrderEA.ex4").read_bytes() == b"ex4"
    assert (fx / "MQL4/Presets/FxOrderEA.set").read_bytes() == b"set"
    assert not (fx / "MQL4/Experts/Evil.ex4").exists()
    assert not (other / "MQL4/Experts/FxOrderEA.ex4").exists()
    assert len(r["copied"]) == 2 and not r["errors"]
    r2 = ei.install_once(root, ad)
    assert not r2["copied"] and len(r2["same"]) == 2


def test_no_source_is_noop_and_no_terminal_is_error(tmp_path):
    root, ad = tmp_path / "edge", tmp_path / "ad"
    assert ei.install_once(root, ad)["copied"] == []
    _src(root, {"FxOrderEA.ex4": b"ex4"})
    r = ei.run_and_record(root, root / "state" / "ea_install.json", ad)
    assert r["errors"] and json.loads((root / "state/ea_install.json").read_text())["errors"]


def test_single_unmatched_terminal_is_used(tmp_path):
    root, ad = tmp_path / "edge", tmp_path / "ad"
    t = _term(ad, "A", "")
    _src(root, {"FxOrderEA.ex4": b"v2"})
    ei.install_once(root, ad)
    assert (t / "MQL4/Experts/FxOrderEA.ex4").read_bytes() == b"v2"


def test_token_file_goes_to_files_without_hash(tmp_path):
    root, ad = tmp_path / "edge", tmp_path / "ad"
    t = _term(ad, "A", r"C:\Program Files (x86)\FXCM MetaTrader 4")
    _src(root, {"FxOrderEA.token": b"sekret"})
    r = ei.install_once(root, ad)
    assert (t / "MQL4/Files/FxOrderEA.token").read_bytes() == b"sekret"
    assert r["copied"][0].startswith("FxOrderEA.token →")


def _quote_update(tmp_path, monkeypatch):
    import hashlib
    r, ad = tmp_path / "edge", tmp_path / "ad"
    term = _term(ad, "desk", r"C:\Program Files (x86)\FXCM MetaTrader 4")
    dst = term / "MQL4/Experts"
    src = r / "ea/quotes"
    src.mkdir(parents=True)
    for folder, version, name in ((dst, "old", "BRIDGE_PREVIOUS"), (src, "new", "BRIDGE_RELEASE")):
        hashes = {}
        for n in ei.BRIDGE_RELEASE:
            (folder / n).write_bytes((version + n).encode())
            hashes[n] = hashlib.sha256((version + n).encode()).hexdigest()
        monkeypatch.setattr(ei, name, hashes)
    (dst / "FxOrderEA.ex4").write_bytes(b"untouched")
    return r, ad, src, dst


def test_release_matches_readonly_ea_with_loopback_default():
    path = Path(__file__).resolve().parents[1] / "mt4" / "FxBridgeEA.mq4"
    assert ei._sha(path) == ei.BRIDGE_RELEASE[path.name]
    text = " ".join(path.read_text(encoding="utf-8-sig").split())
    assert f'#property version "{ei.BRIDGE_VERSION}"' in text
    assert f'#define EA_VERSION "{ei.BRIDGE_VERSION}"' in text
    assert 'input string InpUrl = "http://127.0.0.1";' in text
    assert 'input string InpToken = "";' in text
    assert 'input bool InpAutoSyncSymbols = true;' in text


def test_quote_upgrade_verifies_pair_backs_up_and_repeats_without_writes(tmp_path, monkeypatch):
    r, ad, src, dst = _quote_update(tmp_path, monkeypatch)
    result = ei.install_once(r, ad)
    assert not result["errors"] and set(result["copied"]) == set(ei.BRIDGE_RELEASE)
    assert result["bridge_version"] == ei.BRIDGE_VERSION
    for n in ei.BRIDGE_RELEASE:
        assert (dst / n).read_bytes() == (src / n).read_bytes()
        assert ei._sha(dst.parent / result["bridge_backup"] / n) == ei.BRIDGE_PREVIOUS[n]
    assert (dst / "FxOrderEA.ex4").read_bytes() == b"untouched"
    assert set(ei.install_once(r, ad)["same"]) == set(ei.BRIDGE_RELEASE)


def test_quote_upgrade_never_combines_two_known_releases(tmp_path, monkeypatch):
    r, ad, src, dst = _quote_update(tmp_path, monkeypatch)
    original = (dst / "FxBridgeEA.ex4").read_bytes()
    (dst / "FxBridgeEA.ex4").write_bytes((src / "FxBridgeEA.ex4").read_bytes())
    assert "版本不一致" in ei.install_once(r, ad)["errors"][0]
    assert not list(dst.parent.glob("FxBridgeBackup-*"))
    (dst / "FxBridgeEA.ex4").write_bytes(original)
    monkeypatch.setattr(ei, "BRIDGE_102", ei.BRIDGE_PREVIOUS)
    monkeypatch.setattr(ei, "BRIDGE_PREVIOUS", ei.BRIDGE_RELEASE)
    assert ei.install_once(r, ad)["bridge_version"] == ei.BRIDGE_VERSION


def test_quote_update_rejects_modified_files_and_ambiguous_terminal(tmp_path, monkeypatch):
    r, ad, src, dst = _quote_update(tmp_path, monkeypatch)
    for folder in (dst, src):
        exe = folder / "FxBridgeEA.ex4"
        saved = exe.read_bytes()
        exe.write_bytes(b"other")
        assert ei.install_once(r, ad)["errors"]
        assert exe.read_bytes() == b"other"
        exe.write_bytes(saved)
    _term(ad, "duplicate", r"D:\FXCM MetaTrader 4")
    assert ei.install_once(r, ad)["errors"]
    assert not list(dst.parent.glob("FxBridgeBackup-*"))


def test_quote_upgrade_rolls_back_if_terminal_locks_binary(tmp_path, monkeypatch):
    r, ad, src, dst = _quote_update(tmp_path, monkeypatch)
    replace = ei.os.replace

    def locked(source, target):
        if target == dst / "FxBridgeEA.ex4":
            raise PermissionError("locked")
        return replace(source, target)

    monkeypatch.setattr(ei.os, "replace", locked)
    assert ei.install_once(r, ad)["errors"]
    assert {n: ei._sha(dst / n) for n in ei.BRIDGE_RELEASE} == ei.BRIDGE_PREVIOUS
