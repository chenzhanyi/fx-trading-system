"""重生任務只從來源立案，不能繼承原版資格，亦不能用舊畫面重覆排隊。"""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fx.genflow import state
from fx.genflow.flow import FlowError
from fx.genflow.regeneration import preview, regenerate
from fx.inbox.claims import RESULT_CUT
from fx.inbox.ingest import SourceArchive
from test_genflow import Env, _req
from test_genflow_service import console, owner, post, sample, wait_for  # noqa: F401


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, git_commit=False)
    e.flow.shutdown()
    e.start_flow(workers=False)
    try:
        yield e
    finally:
        e.flow.shutdown()


def snapshot(directory):
    return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


@pytest.mark.parametrize("status", ["frozen", "eliminated", "engine_gap", "skipped", "imported", "running"])
def test_original_task_and_results_untouched_and_no_model_or_qualification_reuse(env, status):
    d = env.imp("alpha", symbol="XAUUSD", tf_hint="M1", auto_freeze=True)
    state.update(d, state=status, models={"sheet": {"model": "obsolete"}}, origin={"family_id": "family_a"})
    for name in ("凍結.json", "篩選記錄.json", "校驗記錄.json", "strategy.py"):
        (d / name).write_text("舊記錄")
    before = snapshot(d)
    info = preview(env.flow, "alpha")
    assert info["models"]["sheet"].startswith(env.cfg.model)
    assert info["source"] == "原始說明" and "text" not in info
    assert [p for p in env.root.iterdir() if p.name.startswith("alpha")] == [d]
    result = regenerate(env.flow, "alpha", {"revision": info["revision"]})
    assert result["queued"] and result["code"] == "alpha_rg1"
    child = env.root / result["code"]
    new = state.read(child)
    assert new["state"] == "queued" and new["queued_step"] == "sheet"
    assert new["symbol"] == "XAUUSD" and new["tf_hint"] == "M1"
    assert new["origin"]["family_id"] == "family_a" and new["origin"]["parent_code"] == "alpha"
    assert new["models"] == {} and not new["auto_freeze"] and new["ruling_mode"] == "manual"
    assert snapshot(d) == before
    assert set(snapshot(child)) == {Path(state.STATE_NAME), Path(state.SOURCE_DIR) / state.ORIGINAL_NAME}
    assert preview(env.flow, "alpha")["new_code"] == "alpha_rg2"


def test_concurrent_submissions_of_same_preview_create_one_child(env):
    env.imp("alpha")
    revision = preview(env.flow, "alpha")["revision"]

    def submit(_):
        try:
            return regenerate(env.flow, "alpha", {"revision": revision})["code"]
        except FlowError as exc:
            return exc.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, range(2)), key=str) == [409, "alpha_rg1"]
    assert not (env.root / "alpha_rg2").exists()


def test_inbox_origin_is_resolved_by_key_again_and_cannot_be_replaced_with_text(env):
    d = env.imp("packet_i01", symbol="EURUSD")
    state.update(d, origin={"kind": "收件庫", "key": "k:I01", "fingerprint": "fp", "plan": "retired"})
    called = []

    def resolve(ref):
        called.append(ref)
        return {"text": "# 核對後的想法", "symbol": "EURUSD", "tf_hint": "M5", "fingerprint": "fp"}

    env.flow.inbox_source_resolver = resolve
    info = preview(env.flow, d.name)
    assert info["source"] == "收件庫原始想法" and not called
    with pytest.raises(FlowError):
        regenerate(env.flow, d.name, {"revision": info["revision"], "text": "覆蓋原件"})
    assert not called
    result = regenerate(env.flow, d.name, {"revision": info["revision"]})
    assert called == [{"key": "k:I01", "fingerprint": "fp", "symbol": "EURUSD"}]
    copy = state.read(env.root / result["code"])
    assert copy["origin"]["family_id"] == "packet" and copy["origin"]["parent_code"] == d.name
    assert "plan" not in copy["origin"] and copy["source_capture"]["kind"] == "inbox"
    env.flow.inbox_source_resolver = lambda ref: (_ for _ in ()).throw(ValueError("指紋已更改"))
    with pytest.raises(FlowError, match="指紋已更改"):
        regenerate(env.flow, d.name, {"revision": preview(env.flow, d.name)["revision"]})
    assert not (env.root / "packet_i01_rg2").exists()


def test_manual_regeneration_recovers_rule_from_sealed_raw_source(env):
    rule = "CountIf(LHLL, N) >= k（高胜率原版取 N = 3, k = 3；高样本版取 N = 2, k = 1）"
    raw = f"# 方法\r\n{rule}\r\n单笔平均利润从 9.6点 放大 3.7倍 至 35.7点"
    d = env.imp("legacy_manual", text=raw)
    primary = d / state.SOURCE_DIR / state.ORIGINAL_NAME
    # Represent a legitimate import made by the earlier filter.
    previous = f"# 方法\nCountIf(LHLL, {RESULT_CUT}\n单笔平均利润 35.7点".encode()
    primary.write_bytes(previous)
    capture = state.read(d)["source_capture"]
    state.update(d, source_capture={**capture, "prepared_sha256": hashlib.sha256(previous).hexdigest(),
                                    "prepared_size_bytes": len(previous)})
    before = snapshot(d)
    plan = preview(env.flow, d.name)
    assert "text" not in plan
    new = env.root / regenerate(env.flow, d.name, {"revision": plan["revision"]})["code"]
    source = (new / state.SOURCE_DIR / state.ORIGINAL_NAME).read_text()
    assert rule in source and "35.7" not in source and RESULT_CUT in source
    child = state.read(new)
    assert child["origin"]["parent_code"] == d.name
    assert child["source_capture"]["raw_sha256"] == capture["raw_sha256"]
    archive = SourceArchive(env.flow.data_dir / "source_archive")
    assert archive.verify(child["source_capture"]["archive"]) == raw.encode()
    assert snapshot(d) == before

    (archive.root / capture["archive"]["archive_ref"]).unlink()
    with pytest.raises(FlowError, match="封存驗證失敗"):
        preview(env.flow, d.name)
    assert not (env.root / f"{d.name}_rg2").exists()


def test_legacy_primary_is_available_until_a_capture_was_registered(env):
    d = state.create(env.root, code="legacy", text="D = 12；持有 12 根K線。", symbol="EURUSD",
                     tf_hint="D1", auto_freeze=False, filename="legacy.md")
    plan = preview(env.flow, d.name)
    new = env.root / regenerate(env.flow, d.name, {"revision": plan["revision"]})["code"]
    assert (new / state.SOURCE_DIR / state.ORIGINAL_NAME).read_bytes() == (d / state.SOURCE_DIR / state.ORIGINAL_NAME).read_bytes()
    child = state.read(new)
    child.pop("source_capture")
    state.write(new, child)
    with pytest.raises(FlowError, match="缺少匯入核驗記錄"):
        preview(env.flow, new.name)


def test_handwritten_builtin_and_missing_material(env):
    d = env.root / ("a" * 48)
    d.mkdir()
    (d / "strategy.py").write_text("raise ValueError('不應載入')")
    sheet = d / "規則單.md"
    sheet.write_text("# 手寫策略\n## 基本信息\n\n| 項目 | 內容 |\n|---|---|\n| 品種 | EURUSD |\n| 判定週期 | H4 |\n| 版本 | 2 |\n")
    info = preview(env.flow, d.name)
    assert info["source"] == "現有規則單" and info["symbol"] == "EURUSD"
    assert state.CODE_RE.fullmatch(info["new_code"])
    sheet.write_text(sheet.read_text() + "新規則")
    with pytest.raises(FlowError) as stale:
        regenerate(env.flow, d.name, {"revision": info["revision"]})
    assert stale.value.status == 409 and not (env.root / info["new_code"]).exists()
    info = preview(env.flow, d.name)
    result = regenerate(env.flow, d.name, {"revision": info["revision"]})
    child = state.read(env.root / result["code"])
    assert child["tf_hint"] == "H4" and child["origin"]["parent_version"] == 2
    sheet.unlink()
    info = preview(env.flow, d.name)
    assert info["needs_text"]
    assert regenerate(env.flow, d.name, {"revision": info["revision"], "text": "均線交叉", "symbol": "EURUSD"})["queued"]
    info = preview(env.flow, "ma_cross")
    assert not info["needs_text"] and not info["symbol"]
    with pytest.raises(FlowError):
        regenerate(env.flow, "ma_cross", {"revision": info["revision"]})
    result = regenerate(env.flow, "ma_cross", {"revision": info["revision"], "symbol": "XAUUSD"})
    assert result["queued"] and state.read(env.root / result["code"])["symbol"] == "XAUUSD"


def test_refuse_unsafe_sources_and_keep_created_child_if_start_fails(env, monkeypatch):
    for code in ("none", "../outside", "alpha/../beta"):
        with pytest.raises(FlowError):
            preview(env.flow, code)
    d = env.imp("alpha")
    original = d / state.SOURCE_DIR / state.ORIGINAL_NAME
    prepared = original.read_bytes()
    (env.root / "link").symlink_to(d)
    with pytest.raises(FlowError):
        preview(env.flow, "link")
    original.unlink()
    original.symlink_to(d / state.STATE_NAME)
    with pytest.raises(FlowError):
        preview(env.flow, d.name)
    original.unlink()
    original.write_text("# 新來源")
    with pytest.raises(FlowError, match="已準備來源在導入後改變"):
        preview(env.flow, d.name)
    original.write_bytes(prepared)
    info = preview(env.flow, d.name)
    monkeypatch.setattr(env.flow, "start", lambda codes: {"results": {codes[0]: {"ok": False, "error": "忙碌"}}})
    result = regenerate(env.flow, d.name, {"revision": info["revision"]})
    assert not result["queued"] and result["error"] == "忙碌"
    assert state.read(env.root / result["code"])["state"] == "imported"


def test_http_and_owner_guards_real_service_with_disposable_provider(sample):
    e = sample
    route = "/api/gen/alpha/regenerate"
    with owner(e) as client, console(e) as web:
        status, imported = post(web, "/api/gen/import", client.list()["expected"],
                                items=[{"filename": "alpha.md", "code": "alpha", "text": "# 來源\n按已收盤均線入場。"}])
        assert status == 200 and imported["results"][0]["ok"]
        d = e.root / "alpha"
        before = snapshot(d)
        status, plan = _req(web, "GET", route)
        assert status == 200 and plan["generation_service"]["available"]
        revision = plan["revision"]
        assert _req(web, "POST", route, {"revision": revision})[0] in (401, 403)
        assert post(web, route, {**plan["expected"], "owner": "old"}, revision=revision)[0] == 409
        assert post(web, route, {**plan["expected"], "queue": {}}, revision=revision)[0] == 409
        assert not (e.root / plan["new_code"]).exists() and e.calls() == []
        status, result = post(web, route, plan["expected"], revision=revision)
        assert status == 200 and result["queued"] and result["code"] == plan["new_code"]
        wait_for(lambda: e.calls("sheet"))
        assert post(web, route, plan["expected"], revision=revision)[0] == 409
        expected = client.list()["expected"]
        assert post(web, "/api/gen/cancel", expected, codes=[result["code"]])[0] == 200
        assert snapshot(d) == before and len(e.calls()) == 1


def test_regenerated_strategy_can_lead_back_to_its_parent(env):
    from test_console_catalog_performance import _app, _console
    env.imp("alpha")
    (env.root / "alpha" / "規則單.md").write_text("# 初稿")
    plan = preview(env.flow, "alpha")
    child = regenerate(env.flow, "alpha", {"revision": plan["revision"]})["code"]
    (env.root / child / "規則單.md").write_text("# 另建草稿")
    site = _console(env.repo, _app(env.repo))
    assert site.strategy_detail(child)[1]["gen"]["regenerated_from"] == "alpha"
    assert "regenerated_from" not in site.strategy_detail("alpha")[1]["gen"]
