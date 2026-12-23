"""Legacy adjudication only writes in a synthetic repository with its own ledgers."""
import hashlib
import io
import json
import subprocess
import tarfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fx.data import config
from fx.genflow import state as flow
from fx.inbox import extract, packet, scan
from fx.inbox.lineage import family_id_for_key
from fx.inbox.store import code_for
from fx.screen import legacy_review as review
from fx.screen.legacy_history import ARCHIVE, archived_record, locations
from fx.screen.v2_lineage import LineageError, LineageLedger
from fx.stratgen import freeze
from fx.stratgen.sheet import CODE_NAME, SHEET_NAME

from test_inbox_ingest import _packet_text


def write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def read(path):
    return json.loads(path.read_bytes())


def archive(root, records):
    base = root / ".cache/archive"
    base.mkdir(parents=True, exist_ok=True)
    archive_path = base / f"{ARCHIVE}.tar.gz"
    files = []
    with tarfile.open(archive_path, "w:gz") as bundle:
        for code, record in records.items():
            raw = json.dumps(record).encode()
            name = f"strategies/{code}/篩選記錄.json"
            header = tarfile.TarInfo(name)
            header.size = len(raw)
            bundle.addfile(header, io.BytesIO(raw))
            files.append({"path": name, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
    write(base / f"{ARCHIVE}.manifest.json", {"files": files,
          "tar_sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest()})


@pytest.fixture()
def original(tmp_path, monkeypatch):
    import yaml
    from fx.screen import v2_rules
    root = tmp_path
    rules = v2_rules.DEFAULT_CONFIG
    local_rules = yaml.safe_load(rules.read_text(encoding="utf-8"))
    local_rules["enabled"] = True
    rules.write_text(yaml.safe_dump(local_rules), encoding="utf-8")
    source = root / "收件/packet.md"
    source.parent.mkdir()
    source.write_text(_packet_text().replace("材料名称：均线测试包",
                      "材料名称：均线测试包\n来源链接：https://www.youtube.com/watch?v=aaaaaaaaaaa"), encoding="utf-8")
    blocks = extract.extract(source)
    parsed = packet.parse(blocks)
    vid = scan.file_video_id(source, parsed)[0] or "doc-" + hashlib.sha256(extract.blocks_to_text(blocks).encode()).hexdigest()[:10]
    key = f"{vid}:I01"
    fingerprint = scan.idea_fingerprint(parsed, parsed["ideas"][0])
    code = code_for(key)
    d = root / "strategies" / code
    (d / "來源").mkdir(parents=True)
    (d / "來源/01-原始說明.md").write_text("原始交易規則", encoding="utf-8")
    raw = (d / "來源/01-原始說明.md").read_bytes()
    (d / SHEET_NAME).write_text(f"""# 測試策略

## 基本信息

| 項目 | 內容 |
|---|---|
| 代號 | {code} |
| 狀態 | 已凍結 |
| 版本 | 1 |
| 品種 | EURUSD |
| 判定週期 | H1 |

## 參數表

| 名稱 | 預設 | 範圍 | 含義 | 來源 |
|---|---|---|---|---|
| n | 2 | 固定 | 週期 | 原文 |

## 凍結記錄
""", encoding="utf-8")
    (d / CODE_NAME).write_text("DEFAULTS = {'n': 2}\n", encoding="utf-8")
    now = "2026-11-17T04:00:00+00:00"
    deps = freeze.deps_sha256()
    monkeypatch.setattr(freeze, "deps_sha256", lambda: deps)
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setenv("FX_RUNS_DIR", str(root / "runs"))
    (root / "runs/_optimization").mkdir(parents=True)
    archive(root, {})
    validation, holdout, _, _ = locations(root)
    for p in (validation, holdout):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# ledger\n", encoding="utf-8")
    hashes = dict(zip(("sheet_sha256", "code_sha256"), freeze.current_hashes(d)))
    period = {"start": "2017-01-01T00:00:00+00:00", "end": "2020-01-01T00:00:00+00:00", "m1_rows": 10}
    cur = {"version": 1, **hashes, "date": now[:10], "frozen_at": now, "verify_time": now,
           "data_range": period, "deps": deps, "trades_sha256": "1" * 64}
    write(d / freeze.FREEZE_NAME, {"code": code, "current": cur, "history": [cur]})
    write(d / freeze.VERIFY_NAME, {"code": code, "version": 1, **hashes, "symbol": "EURUSD", "timeframe": "H1",
          "passed": True, "time": now, "data_range": period, "deps": deps, "trades_sha256": "1" * 64,
          "checks": [{"name": "重跑一致", "passed": True}], "n_trades": 3})
    (d / "抽查").mkdir()
    (d / "抽查/原始抽樣.md").write_text("原始成交抽樣", encoding="utf-8")
    (d / "抽查/原始報告.md").write_text("三筆符合", encoding="utf-8")
    origin = {"kind": "收件庫", "key": key, "plan": "原計劃", "fingerprint": fingerprint, "path": "收件/packet.md",
              "family_id": family_id_for_key(key)}
    write(d / flow.STATE_NAME, {"code": code, "symbol": "EURUSD", "state": "frozen", "origin": origin,
          "source_capture": {"key": key, "fingerprint": fingerprint, "raw_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                             "prepared_sha256": hashlib.sha256(raw).hexdigest()},
          "verify": {"passed": True, "n_trades": 3}, "review": {"verdicts": [{"verdict": "符合"}],
                                                                 "sample": "原始抽樣.md", "report": "原始報告.md"},
          "steps": [{"step": s, "outcome": "ok", "started": now, "finished": now} for s in ("sheet", "impl", "review", "freeze")]})
    write(d.parent / "_收件庫.json", {"ideas": {key: {"code": code, "plan": origin["plan"], "fingerprint": fingerprint,
                                                      "source_file": origin["path"]}}})
    for args in (["init", "-q"], ["add", "strategies"], ["-c", "user.name=Fixture", "-c", "user.email=fx@example.test",
                                                         "commit", "-qm", "original freeze"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return d


def current(d):
    return read(d / freeze.FREEZE_NAME)["current"]


def adjudicate(d, action, note=""):
    return review.apply_legacy(d, action, review.inspect_legacy(d)["revision"], note=note)


def test_fixed_anchor_confirmed_backfill_is_history_only(original, monkeypatch):
    from fx.screen import v2_correlation

    d = original
    cur = current(d)
    old = cur["data_range"]
    old["warmup_from"] = "2016-12-02T00:00:00+00:00"
    write(d / freeze.FREEZE_NAME, {"code": d.name, "current": cur, "history": [cur]})
    receipt = read(d / freeze.VERIFY_NAME)
    receipt.update(data_range={**old, "m1_rows": 126}, time="2026-12-22T12:00:00+00:00",
                   deps={**receipt["deps"], "simulation_sha256": "a" * 64})
    write(d / freeze.VERIFY_NAME, receipt)
    freeze.confirm_deps(d, receipt, changed=[freeze.SIMULATION_FILE])
    # A later receipt with more rows cannot supply original eligibility evidence.
    assert review.inspect_legacy(d)["category"] == "invalid"
    monkeypatch.setattr(v2_correlation, "LEGACY_ANCHOR", d.name)
    assert review.inspect_legacy(d)["category"] == "invalid"
    ref = {"code": d.name, "symbol": "XAUUSD", "freeze_trades_sha256": cur["trades_sha256"],
           **{k: cur[k] for k in review.IDENTITY}}
    write(locations(d.parent.parent)[2] / "fixed-legacy-anchor-XAUUSD-B6.json",
          {**ref, "payload_sha256": review.canonical_hash(ref)})
    result = review.inspect_legacy(d)
    assert result["category"] == "historical"
    assert result["classification"] is None and result["actions"] == ["preserve", "review"]
    assert review.legacy_formal_screen_blocker(d, current(d))
    assert current(d)["data_range"] == old
    for change in ({"start": "2017-01-02T00:00:00Z"}, {"end": "2020-01-02T00:00:00Z"},
                   {"warmup_from": "2016-11-01T00:00:00Z"}, {"m1_rows": 9}, {"m1_rows": True}):
        write(d / freeze.VERIFY_NAME, {**receipt, "data_range": {**receipt["data_range"], **change}})
        assert review.inspect_legacy(d)["category"] == "invalid"
    for change in ({"time": cur["verify_time"]}, {"trades_sha256": "b" * 64},
                   {"deps": cur["deps"]}, {"passed": False}):
        write(d / freeze.VERIFY_NAME, {**receipt, **change})
        assert review.inspect_legacy(d)["category"] == "invalid"
    write(d / freeze.VERIFY_NAME, receipt)
    write(d / freeze.FREEZE_NAME, {"code": d.name, "current": cur, "history": [cur]})
    assert review.inspect_legacy(d)["category"] == "invalid"


def test_proven_first_freeze_requires_explicit_receipt_and_preserves_originals(original):
    d = original
    before = {p: p.read_bytes() for p in d.iterdir() if p.is_file()}
    cur = current(d)
    assert review.qualification_metadata(d, cur) is None
    assert not review.has_qualification(d, 1)
    inspect = review.inspect_legacy(d)
    assert inspect["category"] == "qualifiable", inspect["reason"]
    assert inspect["trade_count"] == 3
    assert not (d / review.RECEIPT_NAME).exists()
    assert not locations(d.parent.parent)[3].exists()
    approved = review.apply_legacy(d, "qualify", inspect["revision"], note="原件已核對")
    assert approved["status"] == "qualified", approved["reason"]
    assert review.apply_legacy(d, "qualify", inspect["revision"], note="原件已核對") == approved
    assert review.effective_metadata(d, cur, check_sources=True)["classification"] == "A"
    assert review.validated_disposition(d, cur)["status"] == "qualified"
    assert review.has_qualification(d, 1) and not review.has_qualification(d, 2)
    assert before == {p: p.read_bytes() for p in before}
    assert not locations(d.parent.parent)[3].exists()


@pytest.mark.parametrize("mutated", ["source", "strategy"])
def test_changed_or_unverifiable_evidence_cannot_replay_approval(original, mutated):
    d = original
    assert adjudicate(d, "qualify")["status"] == "qualified"
    cur = current(d)
    if mutated == "source":
        (d / review.ORIGINAL).write_text("替換原文", encoding="utf-8")
    elif mutated in ("state", "family"):
        st = read(d / flow.STATE_NAME)
        if mutated == "state":
            st["steps"][0]["outcome"] = "error"
        else:
            st["origin"]["family_id"] = "another-family"
        write(d / flow.STATE_NAME, st)
    elif mutated == "packet":
        (d.parent.parent / "收件/packet.md").write_text("改動", encoding="utf-8")
    elif mutated == "verification":
        v = read(d / freeze.VERIFY_NAME)
        v["trades_sha256"] = "2" * 64
        write(d / freeze.VERIFY_NAME, v)
    elif mutated == "strategy":
        (d / CODE_NAME).write_text("DEFAULTS = {}")
    else:
        path = d.parent.parent / "runs/_optimization/20261118/batch.json"
        write(path, {"strategy": d.name} if mutated == "optimizer" else {})
    assert review.validated_disposition(d, cur) is None
    assert review.qualification_metadata(d, cur) is None
    assert review.has_qualification(d, 1)
    with pytest.raises(LineageError):
        review.effective_metadata(d, cur)


@pytest.mark.parametrize("mutated", ["state", "packet", "verification", "family", "optimizer", "unreadable_batch",
                                     "archive", "validation_use"])
def test_qualification_is_pinned_at_approval_and_survives_later_mutable_changes(original, mutated):
    """Review 2026-12-06 #6: sibling tuning, re-verification, flow-state rewrites or environment
    hiccups after approval must not retroactively disqualify (and silently drop) the version."""
    d = original
    assert adjudicate(d, "qualify")["status"] == "qualified"
    cur = current(d)
    meta = review.effective_metadata(d, cur, check_sources=True)
    if mutated in ("state", "family"):
        st = read(d / flow.STATE_NAME)
        if mutated == "state":
            st["steps"][0]["outcome"] = "error"
        else:
            st["origin"]["family_id"] = "another-family"
        write(d / flow.STATE_NAME, st)
    elif mutated == "packet":
        (d.parent.parent / "收件/packet.md").write_text("改動", encoding="utf-8")
    elif mutated == "verification":
        v = read(d / freeze.VERIFY_NAME)
        v["trades_sha256"] = "2" * 64
        write(d / freeze.VERIFY_NAME, v)
    elif mutated == "archive":
        (d.parent.parent / f".cache/archive/{ARCHIVE}.tar.gz").write_bytes(b"corrupt")
    elif mutated == "validation_use":
        validation = locations(d.parent.parent)[0]
        validation.write_text("\t".join(["2026-12-01T00:00:00+00:00", d.name, "v1", cur["sheet_sha256"],
                                         cur["code_sha256"], "EURUSD", "H1", "2021-01-01", "2024-01-01", "通過"]) + "\n")
    else:
        path = d.parent.parent / "runs/_optimization/20261118/batch.json"
        write(path, {"strategy": d.name} if mutated == "optimizer" else {})
    assert review.validated_disposition(d, cur)["status"] == "qualified"
    assert review.qualification_metadata(d, cur) == meta
    assert review.effective_metadata(d, cur) == meta
    view = review.inspect_legacy(d)
    assert view["status"] == "qualified" and view["classification"] == "A"


def test_originally_different_generation_history_is_never_rehabilitated_by_an_edit(original):
    d = original
    st = read(d / flow.STATE_NAME)
    st["verify"]["memo"] = "事後加註"
    write(d / flow.STATE_NAME, st)
    view = review.inspect_legacy(d)
    assert view["category"] == "unproven" and "qualify" not in view["actions"]
    assert "首次" in view["reason"] or "凍結時" in view["reason"]


def test_review_close_reopen_and_conflicting_retry(original):
    d = original
    first = review.inspect_legacy(d)
    with ThreadPoolExecutor(2) as pool:
        decisions = list(pool.map(lambda _: review.apply_legacy(d, "review", first["revision"]), [1, 2]))
    assert all(row["status"] == "review" and len(row["history"]) == 1 for row in decisions)
    with pytest.raises(review.LegacyReviewError, match="已改變"):
        review.apply_legacy(d, "qualify", first["revision"])
    with pytest.raises(review.LegacyReviewError, match="說明"):
        adjudicate(d, "close_review")
    assert adjudicate(d, "close_review", "原始依據尚不足")["status"] == "closed"
    assert adjudicate(d, "reopen", "補查原件")["status"] == "review"
    assert adjudicate(d, "defer", "待提供完整原件")["status"] == "deferred"
    assert review.validated_disposition(d)["action"] == "defer"
    assert review.qualification_metadata(d, current(d)) is None
    assert len(review.inspect_legacy(d)["history"]) == 4


def test_matching_archived_legacy_result_is_history_not_a_refusal(original):
    """Ruling 2026-12-06: old-system screened freezes are re-run under the two-round flow."""
    d = original
    rec = {"code": d.name, **{k: current(d)[k] for k in review.IDENTITY}, "passed": False, "stopped_at": 2}
    archive(d.parent.parent, {d.name: rec})
    view = review.inspect_legacy(d)
    assert view["category"] == "qualifiable" and "qualify" in view["actions"], view["reason"]
    assert view["evidence"]["historical"]["archived_record"]["stopped_at"] == 2   # still visible as history
    assert archived_record(d, current(d))["stopped_at"] == 2
    assert archived_record(d, {**current(d), "code_sha256": "2" * 64}) is None
    assert review.legacy_formal_screen_blocker(d, current(d)) is None
    assert adjudicate(d, "qualify")["status"] == "qualified"
    assert review.screen_metadata(d, current(d))["classification"] == "A"
    assert (d.parent.parent / f".cache/archive/{ARCHIVE}.tar.gz").exists()   # archive never deleted
    assert not (d / "篩選記錄.json").exists()


def test_validation_or_preexisting_family_cannot_be_bypassed(original):
    d = original
    cur = current(d)
    view = review.inspect_legacy(d)
    validation, _, _, ledger_path = locations(d.parent.parent)
    validation.write_text("\t".join(["2026-11-20T00:00:00+00:00", d.name, "v1", cur["sheet_sha256"], cur["code_sha256"],
                                     "EURUSD", "H1", "2021-01-01", "2024-01-01", "通過"]) + "\n")
    assert review.inspect_legacy(d)["category"] == "historical"
    with pytest.raises(review.LegacyReviewError):
        review.apply_legacy(d, "qualify", view["revision"])
    validation.write_text("")
    assert review.inspect_legacy(d)["category"] == "qualifiable"
    ledger = LineageLedger(ledger_path)
    ledger.register_family("EURUSD", view["family_id"], "B",
        {"references": [{"uri": "old:test", "sha256": "e" * 64}], "tunable_parameters": True},
        strategy_code="prior", version_id="prior:v1", freeze_fingerprints={"sheet_sha256": "c" * 64})
    failed = review.inspect_legacy(d)
    assert failed["category"] == "unproven" and "家族" in failed["reason"]


def test_normal_first_round_writes_do_not_erase_preexisting_qualification(original):
    from fx.screen.v2_rules import load_rules
    d, cur = original, current(original)
    assert adjudicate(d, "qualify")["status"] == "qualified"
    meta = review.effective_metadata(d, cur)
    validation, _, _, ledger_path = locations(d.parent.parent)
    ledger = LineageLedger(ledger_path)
    fp = {k: cur[k] for k in review.IDENTITY[1:]}
    identifier = f"{d.name}:v1"
    ledger.register_family("EURUSD", meta["family_id"], "A", meta["family_source_evidence"],
                           version_evidence=meta["source_evidence"], strategy_code=d.name,
                           version_id=identifier, freeze_fingerprints=fp)
    ledger.reserve_first_round("EURUSD", meta["family_id"], identifier, "legitimate", fp, load_rules())
    validation.write_text("\t".join([datetime.now(timezone.utc).isoformat(), d.name, "v1", *fp.values(),
                                     "EURUSD", "H1", "2021-01-01", "2024-01-01", "通過"]) + "\n")
    score = {"code": d.name, "version": 1, **fp, "passed": True, "ruleset_id": "two_round_v2",
             "lineage": {"family_id": meta["family_id"], "classification": "A"},
             "legacy_qualification_sha256": review.canonical_hash(meta)}
    write(d / "篩選記錄.json", score)
    assert review.effective_metadata(d, cur) == meta
    assert review.record_qualification_matches(d, score)
    assert not review.record_qualification_matches(d, {**score, "family_id": "unrelated"})
    (d / review.ORIGINAL).write_text("原件已改", encoding="utf-8")
    assert not review.record_qualification_matches(d, score)
    assert review.record_qualification_matches(d, {"code": d.name})


def test_broken_archive_symlink_legacy_null_and_altered_journal_all_fail_closed(original):
    d = original
    assert adjudicate(d, "qualify")["status"] == "qualified"
    cur = current(d)
    assert review.screen_metadata(d, {**cur, "screen_v2": None}) is None
    with pytest.raises(LineageError):
        review.effective_metadata(d, {**cur, "screen_v2": None})
    tar = d.parent.parent / f".cache/archive/{ARCHIVE}.tar.gz"
    tar.write_bytes(b"corrupt")
    # A pinned qualification does not depend on the (environmental) archive after approval.
    assert review.qualification_metadata(d, cur) is not None
    book = read(d / review.RECEIPT_NAME)
    book["history"][0]["note"] += "changed"
    write(d / review.RECEIPT_NAME, book)
    with pytest.raises(review.LegacyReviewError):
        review.inspect_legacy(d)
    assert review.has_qualification(d, 1)
    (d / review.RECEIPT_NAME).unlink()
    (d / review.RECEIPT_NAME).symlink_to(d / freeze.FREEZE_NAME)
    assert not review.validated_disposition(d)
    assert review.has_qualification(d, 1)


def test_zero_requires_same_generation_verify_and_no_sample_conclusion(original):
    d = original
    vr = read(d / freeze.VERIFY_NAME)
    vr.update(n_trades=0, n_long=0, n_short=0, zero_trades_need_review=True)
    write(d / freeze.VERIFY_NAME, vr)
    assert review.inspect_legacy(d)["category"] == "unproven"
    state = read(d / flow.STATE_NAME)
    state.update(verify={"passed": True, "n_trades": 0}, review={"skipped": True})
    write(d / flow.STATE_NAME, state)
    view = review.inspect_legacy(d)
    assert view["category"] == "zero_trades" and view["evidence"]["verify_start"].startswith("2017")
    assert adjudicate(d, "defer")["status"] == "deferred"
    assert review.validated_disposition(d)["source_fingerprint"] == state["origin"]["fingerprint"]
    vr["sheet_sha256"] = "2" * 64
    write(d / freeze.VERIFY_NAME, vr)
    assert review.validated_disposition(d) is None


def test_check_stops_successor_relabeling_and_does_not_allocate_ledger(original):
    d = original
    fz = read(d / freeze.FREEZE_NAME)
    meta = {"classification": "A", "family_id": "another", "family_source_evidence": {}}
    archive(d.parent.parent, {d.name: {"code": d.name, **{k: current(d)[k] for k in review.IDENTITY},
                                      "passed": False, "stopped_at": 2}})
    assert review.successor_metadata(d, fz, meta, "EURUSD") == meta   # archived verdict is history only
    validation = locations(d.parent.parent)[0]
    validation.write_text("\t".join(["2026-11-20T00:00:00+00:00", d.name, "v1", current(d)["sheet_sha256"],
                                     current(d)["code_sha256"], "EURUSD", "H1", "2021-01-01", "2024-01-01", "通過"]) + "\n")
    with pytest.raises(LineageError, match="驗證段"):
        review.successor_metadata(d, fz, meta, "EURUSD")
    validation.write_text("")
    archive(d.parent.parent, {})
    adjudicate(d, "qualify")
    assert review.has_qualification(d, None)
    with pytest.raises(LineageError, match="更換來源、家族或分類"):
        review.successor_metadata(d, fz, meta, "EURUSD")
    native = review.effective_metadata(d, current(d))
    with pytest.raises(LineageError, match="事前申報"):
        review.successor_metadata(d, fz, native, "EURUSD")
    assert not locations(d.parent.parent)[3].exists()


def test_incomplete_archived_verdict_is_explicitly_unknown(original):
    d = original
    rec = {"code": d.name, **{k: current(d)[k] for k in review.IDENTITY}, "passed": "false"}
    archive(d.parent.parent, {d.name: rec})
    view = review.inspect_legacy(d)
    assert view["category"] == "qualifiable"
    assert view["evidence"]["historical"]["archived_record"]["passed"] is None
    assert archived_record(d, current(d)) is None


def test_apply_detects_artifact_change_before_publishing(original, monkeypatch):
    d = original
    expected = review.inspect_legacy(d)["revision"]
    real = review._snapshot
    calls = 0

    def concurrent_change(directory, events):
        nonlocal calls
        calls += 1
        if calls == 2:
            (d / CODE_NAME).write_text("DEFAULTS = {}\n", encoding="utf-8")
        return real(directory, events)

    monkeypatch.setattr(review, "_snapshot", concurrent_change)
    with pytest.raises(review.LegacyReviewError, match="變更"):
        review.apply_legacy(d, "qualify", expected)
    assert not (d / review.RECEIPT_NAME).exists()


def test_formal_legacy_guard_leaves_unrelated_freezes_available(original):
    d = original
    cur = current(d)
    assert review.legacy_formal_screen_blocker(d, cur) is None
    archive(d.parent.parent, {d.name: {"code": d.name, **{k: cur[k] for k in review.IDENTITY}, "passed": False}})
    assert review.legacy_formal_screen_blocker(d, cur) is None   # ruling 2026-12-06: no re-judgement refusal
    assert review.legacy_formal_screen_blocker(d, {**cur, "version": 2}) is None
    assert review.legacy_formal_screen_blocker(d, {**cur, "screen_v2": {"family_id": "native"}}) is None
    archive(d.parent.parent, {})
    adjudicate(d, "review")
    assert review.legacy_formal_screen_blocker(d, cur, list_only=True)
    assert review.legacy_formal_screen_blocker(d, cur)
    (d / review.ORIGINAL).write_text("已改")
    assert review.validated_disposition(d) is None
    assert review.legacy_formal_screen_blocker(d, cur)
    assert review.legacy_formal_screen_blocker(d, None)
