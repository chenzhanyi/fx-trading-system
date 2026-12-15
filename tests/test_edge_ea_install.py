import json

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
