"""COT 策略的代碼生成路徑：lint 對 ctx.cot 的放行條件，以及帶契約的策略能走通 lint + verify（合成數據 + 假 COT 庫）。"""
import json

import pytest

from fx.data import config
from fx.data import cot as cot_mod
from fx.data.cot_context import _canonical_hash, normalize_requirements, validate_cot_evidence
from fx.inbox import cot_eligibility
from fx.stratgen import codecheck as cc
from fx.stratgen.lint import has_cot_binding, lint
from fx.stratgen.verify import verify

from conftest import random_walk_m1
from stratgen_util import SYNTH_TUNE, copy_demo, errs
from test_cot_context import Observation, Store

REQ = [{"id": "eur_noncommercial", "contract_code": "099741", "report_type": "legacy",
        "category": "noncommercial", "series": "futures_only", "fields": ["long", "short", "net"]}]
BINDING = {"cot_data_manifest_sha256": "d" * 64,
           "requirements_sha256": _canonical_hash([dict(r) for r in normalize_requirements(REQ)]),
           "requirements": REQ}

BODY = '''
class Strategy:
{decl}
    def __init__(self, **params):
        self.params = params

    def on_bar(self, ctx):
        row = ctx.{attr}.as_of("eur_noncommercial")  # [E1]
        return None
'''


def c09(decl: bool, attr="cot", **kw):
    src = BODY.format(decl=f"    COT_REQUIREMENTS = {REQ!r}\n" if decl else "", attr=attr)
    return [f.msg for f in cc.check_code(src, sheet_ids={"E1"}, deleted_ids=set(), params=None, **kw)
            if f.check == "C09"]


@pytest.mark.parametrize("cot_bound", [None, True])
def test_ctx_cot_allowed_only_with_declaration(cot_bound):
    assert c09(True, cot_bound=cot_bound) == []
    assert c09(False, cot_bound=cot_bound) and "COT_REQUIREMENTS" in c09(False, cot_bound=cot_bound)[0]


def test_ctx_cot_denied_without_task_binding_even_if_declared():
    msgs = c09(True, cot_bound=False)
    assert msgs and "沒有已核准 COT 契約" in msgs[0]


def test_other_ctx_attrs_still_rejected_with_declaration():
    assert c09(True, attr="calendar", cot_bound=True)
    assert c09(True, attr="calendar") and c09(False, attr="calendar")


def test_declaration_must_be_on_strategy_class():
    src = BODY.format(decl="", attr="cot").replace("class Strategy:", f"COT_REQUIREMENTS = {REQ!r}\n\nclass Strategy:")
    assert any(f.check == "C09" for f in cc.check_code(src, sheet_ids={"E1"}, deleted_ids=set(), params=None))


def test_has_cot_binding_reads_state_or_freeze(tmp_path):
    assert not has_cot_binding(tmp_path)
    (tmp_path / "流程狀態.json").write_text(json.dumps({"source_capture": {"cot_binding": None}}), encoding="utf-8")
    assert not has_cot_binding(tmp_path)
    (tmp_path / "流程狀態.json").write_text(json.dumps({"source_capture": {"cot_binding": BINDING}}), encoding="utf-8")
    assert has_cot_binding(tmp_path)
    (tmp_path / "流程狀態.json").unlink()
    (tmp_path / "凍結.json").write_text(json.dumps({"current": {"cot_binding": BINDING}}), encoding="utf-8")
    assert has_cot_binding(tmp_path)


def _cot_demo(tmp_path, *, with_state=True):
    d = copy_demo(tmp_path, "cot_demo")
    code = (d / "strategy.py").read_text(encoding="utf-8")
    code = code.replace("class Strategy:\n", f"class Strategy:\n    COT_REQUIREMENTS = {REQ!r}\n", 1)
    code = code.replace("        p = self.params\n        need =",
                        '        p = self.params\n        cot = ctx.cot.as_of("eur_noncommercial")  # [F2]\n'
                        '        cot_long = cot.long\n        need =', 1)
    (d / "strategy.py").write_text(code, encoding="utf-8")
    if with_state:
        (d / "流程狀態.json").write_text(json.dumps({"source_capture": {"kind": "inbox", "cot_binding": BINDING},
                                                   "origin": {"cot_binding": BINDING}}), encoding="utf-8")
    return d


@pytest.fixture
def fake_cot(monkeypatch):
    """換掉資格清單/封存原件核實和磁碟 COT 庫；其餘（loader 的契約比對、ctx.cot 包裝、verify 的證據核對）都是真的。"""
    class PinnedStore(Store):
        release_time_policy = None

    store = PinnedStore(Observation(available_at_utc="2020-01-10T20:30:00Z"))
    monkeypatch.setattr(cot_eligibility, "verify_binding", lambda binding, **k: binding == BINDING)
    monkeypatch.setattr(cot_eligibility, "verify_source_binding", lambda code_dir, binding: binding == BINDING)
    monkeypatch.setattr(cot_mod.CotStore, "from_manifest_sha",
                        classmethod(lambda cls, root, sha, **k: store if sha == BINDING["cot_data_manifest_sha256"]
                                    else (_ for _ in ()).throw(AssertionError(sha))))
    return store


def test_bound_cot_strategy_passes_lint_and_verify(tmp_path, fake_cot):
    d = _cot_demo(tmp_path)
    rep = lint(d)
    assert rep.ok, errs(rep)
    m1 = random_walk_m1(start="2024-03-01", days=30, seed=21)
    rec = verify(d, "2024-03-11", "2024-03-30", m1=m1, segments=SYNTH_TUNE, spec=config.symbol("EURUSD"),
                 progress=lambda *_: None)
    checks = {c["name"]: c["passed"] for c in rec["checks"]}
    assert rec["passed"], checks
    assert checks["所有策略決策均使用核准 COT 且重跑證據一致"]
    assert validate_cot_evidence(rec["cot_evidence"], BINDING, require_actions=True)
    assert rec["cot_evidence"]["decision_count"] > 0 and fake_cot.calls
    saved = json.loads((d / "校驗記錄.json").read_text(encoding="utf-8"))
    assert saved["cot_evidence"] == rec["cot_evidence"]


def test_cot_strategy_without_binding_fails_lint(tmp_path, fake_cot):
    d = _cot_demo(tmp_path, with_state=False)
    assert any("ctx.cot" in m for m in errs(lint(d), "C09"))
