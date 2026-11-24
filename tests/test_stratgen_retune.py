"""retune：只改參數預設值升版凍結；先登記並只提交理由文件，失敗從備份還原。"""
import json
import subprocess

import pytest

from fx.data import config
from fx.stratgen.freeze import freeze, freeze_status
from fx.stratgen.lint import lint
from fx.stratgen.retune import (RetuneRefused, check_values, edit_defaults_source, edit_sheet_text,
                                parse_assignments, read_defaults, retune)
from fx.stratgen.sheet import parse
from fx.stratgen.verify import verify
from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo

M1 = random_walk_m1(start="2024-03-01", days=5, seed=21)


def synth_verify(d, start, end, lint_report):
    return verify(d, "2024-03-04", "2024-03-06", m1=M1, segments=SYNTH_TUNE, spec=config.symbol("EURUSD"),
                  lint_report=lint_report, progress=lambda *_: None)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    d = copy_demo(root / "strategies")
    assert synth_verify(d, None, None, lint(d))["passed"]
    freeze(d)
    git(root.parent, "init", str(root))
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "T")
    git(root, "add", "-A")
    git(root, "commit", "-m", "frozen v1")
    return root, d


def fake_declare(calls):
    def declare(code_dir, *, symbol, rationale, tested_variant, ledger_path, change_category):
        calls.append({"symbol": symbol, "rationale": rationale, "variant": tested_variant,
                      "category": change_category, "status": freeze_status(code_dir)["status"]})
        doc = code_dir / "screen_v2_upgrade_x.json"
        doc.write_text(json.dumps({"rationale": rationale}, ensure_ascii=False), encoding="utf-8")
        rel = doc.relative_to(code_dir.parent.parent).as_posix()
        return {"source_evidence": {"upgrade_declaration": {"reason_doc": rel}}}
    return declare


def test_parse_and_check_values(repo):
    _, d = repo
    assert parse_assignments(["fast=12", "atr_mult=2.5"]) == {"fast": 12, "atr_mult": 2.5}
    with pytest.raises(RetuneRefused):
        parse_assignments(["fast"])
    sheet = parse(d / "規則單.md")
    defaults = read_defaults((d / "strategy.py").read_text(encoding="utf-8"))
    ch = check_values(sheet, defaults, {"fast": 12.0, "atr_mult": 3})
    assert ch["fast"] == {"from": 10, "to": 12, "is_int": True}
    assert ch["atr_mult"]["to"] == 3.0 and isinstance(ch["atr_mult"]["to"], float)
    for bad, msg in (({"fast": 12.5}, "整數"), ({"fast": 25}, "允許範圍"), ({"nope": 1}, "不在參數表"),
                     ({"fast": 10}, "完全相同"), ({"fast": float("nan")}, "有限")):
        with pytest.raises(RetuneRefused, match=msg):
            check_values(sheet, defaults, bad)


def test_edit_defaults_keeps_other_bytes():
    src = ('X = 1  # 注釋\nDEFAULTS = {\n    "fast": 10,  # 快線\n    "rr": 2.0, "k": -3,\n}\n'
           'RANGES = {"fast": (2, 20)}\n')
    out = edit_defaults_source(src, {"fast": {"to": 12, "is_int": True}, "rr": {"to": 2.5, "is_int": False},
                                     "k": {"to": -1, "is_int": True}})
    assert out == src.replace('"fast": 10', '"fast": 12').replace('"rr": 2.0', '"rr": 2.5').replace('-3', '-1')
    assert read_defaults(out) == {"fast": 12, "rr": 2.5, "k": -1}
    out = edit_defaults_source(src, {"rr": {"to": 3.0, "is_int": False}})
    assert '"rr": 3.0' in out and isinstance(read_defaults(out)["rr"], float)


def test_edit_sheet_text_touches_only_declared_cells(repo):
    _, d = repo
    text = (d / "規則單.md").read_text(encoding="utf-8")
    out = edit_sheet_text(text, {"fast": {"to": 12, "is_int": True}}, 2, "- **Q1**（2026-11-23）說明。")
    assert "| 版本 | 2 |" in out and "| 狀態 | 草稿 |" in out
    assert "| fast | 12 | 2–20 | 快線根數 | 〔原文〕 |" in out
    sec = out.split("## 裁定記錄")[1].split("## ")[0]
    assert "無。" not in sec and "- **Q1**（2026-11-23）說明。" in sec
    changed = [(a, b) for a, b in zip(text.splitlines(), out.splitlines()) if a != b]
    assert len(changed) <= 6


def test_retune_end_to_end_commits_only_reason_and_freezes_new_version(repo):
    root, d = repo
    (root / "unrelated.txt").write_text("dirty", encoding="utf-8")
    git(root, "add", "unrelated.txt")              # 別的已暫存改動不能被帶進提交
    calls = []
    out = retune(d, {"fast": 12, "atr_mult": 2.5}, reason="調參段高原中心", repo_root=root,
                 backup_root=root / ".cache" / "bk", verify_fn=synth_verify, declare_fn=fake_declare(calls),
                 expected_version=1, today="2026-11-23", progress=lambda *_: None)
    assert calls[0]["status"] == "frozen"           # 登記時仍是未編輯的凍結版本
    assert calls[0]["category"] == "rule_parameter_adjustment"
    assert out["from_version"] == 1 and out["to_version"] == 2
    st = freeze_status(d)
    assert st["status"] == "frozen" and st["version"] == 2
    assert read_defaults((d / "strategy.py").read_text(encoding="utf-8"))["fast"] == 12
    sheet = parse(d / "規則單.md")
    assert {p.name: p.default_raw for p in sheet.params}["atr_mult"] == "2.5"
    assert any(r.key == out["ruling_id"] and "fast=12" in r.text for r in sheet.rulings)
    assert not lint(d).errors
    files = git(root, "show", "--name-only", "--format=%B", out["reason_commit"])
    assert "strategies/ma_cross_demo/screen_v2_upgrade_x.json" in files
    assert "unrelated.txt" not in files and "strategy.py" not in files
    assert "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" in files
    assert "unrelated.txt" in git(root, "diff", "--cached", "--name-only")
    bk = root / ".cache" / "bk" / "ma_cross_demo"
    assert {p.name for p in next(bk.iterdir()).iterdir()} >= {"規則單.md", "strategy.py", "凍結.json"}


def test_retune_restores_backup_when_verify_fails(repo):
    root, d = repo
    before = {n: (d / n).read_bytes() for n in ("規則單.md", "strategy.py", "凍結.json", "校驗記錄.json")}

    def failing(*a):
        return {"passed": False, "checks": [{"name": "重跑一致", "passed": False}]}
    with pytest.raises(RetuneRefused, match="verify"):
        retune(d, {"fast": 12}, reason="r", repo_root=root, backup_root=root / ".cache" / "bk",
               verify_fn=failing, declare_fn=fake_declare([]), progress=lambda *_: None)
    assert {n: (d / n).read_bytes() for n in before} == before
    assert freeze_status(d)["version"] == 1


def test_retune_refuses_when_frozen_files_not_in_git_head(repo):
    root, d = repo
    git(root, "rm", "--cached", "-q", "strategies/ma_cross_demo/strategy.py")
    git(root, "commit", "-m", "untrack")
    with pytest.raises(RetuneRefused, match="Git HEAD"):
        retune(d, {"fast": 12}, reason="r", repo_root=root, verify_fn=synth_verify,
               declare_fn=fake_declare([]), progress=lambda *_: None)


def test_retune_refuses_wrong_expected_version_and_outside_strategies(repo, tmp_path):
    root, d = repo
    with pytest.raises(RetuneRefused, match="不是預期"):
        retune(d, {"fast": 12}, reason="r", repo_root=root, expected_version=3, declare_fn=fake_declare([]))
    with pytest.raises(RetuneRefused, match="strategies"):
        retune(d, {"fast": 12}, reason="r", repo_root=tmp_path / "elsewhere", declare_fn=fake_declare([]))


def test_retune_uses_screening_side_declaration_and_refuses_without_v2_provenance(repo):
    root, d = repo
    before = (d / "規則單.md").read_bytes()
    with pytest.raises(RetuneRefused, match="升版理由沒有登記"):
        retune(d, {"fast": 12}, reason="r", repo_root=root, backup_root=root / ".cache" / "bk",
               verify_fn=synth_verify, progress=lambda *_: None)
    assert (d / "規則單.md").read_bytes() == before and freeze_status(d)["version"] == 1


def test_retune_registers_unscreened_family_before_declaring(repo, monkeypatch):
    """新生成、從未送篩的 v1：retune 先按篩選端口徑登記家族，再申報升版；不預約第一輪。"""
    import hashlib
    import sqlite3
    from fx.screen.v2_lineage import LineageLedger

    root, d = repo
    (root / "src").symlink_to(config.ROOT / "src")     # 凍結依賴指紋按 ROOT/src 讀；理由文件須落在 ROOT 下
    monkeypatch.setattr(config, "ROOT", root)
    family_source = {"references": [{"uri": "original-idea:demo", "sha256": "1" * 64}],
                     "source_type": "generated_original_idea", "family_id": "fam_demo"}
    evidence = {"tunable_parameters": True, "references": [{"uri": "rule-sheet:demo", "sha256": "2" * 64}]}
    payload = json.loads((d / "凍結.json").read_text(encoding="utf-8"))
    payload["current"]["screen_v2"] = {"family_id": "fam_demo", "classification": "B",
                                       "family_source_evidence": family_source, "source_evidence": evidence}
    (d / "凍結.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    git(root, "commit", "-qam", "v2 provenance")
    current = payload["current"]
    ledger_path = root.parent / "family.sqlite3"

    def failing(*a):
        return {"passed": False, "checks": [{"name": "重跑一致", "passed": False}]}
    with pytest.raises(RetuneRefused, match="verify"):          # 停在申報之後，不走到凍結
        retune(d, {"fast": 12}, reason="調參段高原中心", symbol="EURUSD", repo_root=root,
               ledger_path=ledger_path, backup_root=root / ".cache" / "bk", verify_fn=failing,
               progress=lambda *_: None)
    db = LineageLedger(ledger_path)
    family = db.get_family("EURUSD", "fam_demo")
    assert [(v["version_id"], v["freeze_fingerprints"]) for v in family["versions"]] == [
        ("ma_cross_demo:v1", {"sheet_sha256": current["sheet_sha256"], "code_sha256": current["code_sha256"]})]
    assert family["n"] is None and family["upgrades"] == 1
    assert db.upgrade_intent("EURUSD", "fam_demo", "ma_cross_demo:v2") is not None
    with sqlite3.connect(ledger_path) as con:
        assert con.execute("SELECT COUNT(*) FROM first_round_reservations").fetchone()[0] == 0
    assert "screen_v2_upgrade_ma_cross_demo_v2.json" in git(root, "show", "--name-only", "--format=", "HEAD")

    # 重跑同樣的參數與理由：家族不重複登記、升版次數不多佔。
    with pytest.raises(RetuneRefused, match="verify"):
        retune(d, {"fast": 12}, reason="調參段高原中心", symbol="EURUSD", repo_root=root,
               ledger_path=ledger_path, backup_root=root / ".cache" / "bk2", verify_fn=failing,
               progress=lambda *_: None)
    again = db.get_family("EURUSD", "fam_demo")
    assert len(again["versions"]) == 1 and again["upgrades"] == 1 and again["n"] is None
