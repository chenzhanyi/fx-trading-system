from __future__ import annotations
import copy
import hashlib
import importlib.util
import json
import pathlib
import sys
import subprocess
import pytest

ROOT = pathlib.Path(__file__).parents[1]

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

builder = load("prepare_cot_main_manifest", "scripts/prepare_cot_main_manifest.py")
scheduler = load("run_registered_cot_batches", "scripts/run_registered_cot_batches.py")
coordinator = load("main_batch_coordinator_cot_tests", "scripts/main_batch_coordinator.py")
tracker = load("track_main_batch_second_round_cot_tests", "scripts/track_main_batch_second_round.py")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fake_eligibility(keys, monkeypatch):
    from fx.inbox import cot_eligibility as mod
    entries = {}
    req = [{"id": "gold_legacy", "contract_code": "088691", "report_type": "legacy",
            "category": "Non-Commercial", "series": "futures_only", "fields": ["net"]}]
    req_sha = hashlib.sha256(canonical(req)).hexdigest()
    for key, fp in keys.items():
        source_sha = hashlib.sha256((key + " source").encode()).hexdigest()
        verification = {name: True for name in mod._REQUIRED_ATTESTATIONS}
        verification.update({"source_requirement_sha256": source_sha,
                             "cot_data_manifest_sha256": "a" * 64,
                             "requirements_sha256": req_sha})
        verification["verification_evidence_sha256"] = hashlib.sha256(canonical(verification)).hexdigest()
        entries[key] = {"status": "verified", "source_fingerprint": fp,
                        "source_requirement_sha256": source_sha, "requirements": req,
                        "verification": verification}
    body = {"schema": mod.SCHEMA, "entries": entries}
    body["manifest_sha256"] = hashlib.sha256(canonical(body)).hexdigest()
    monkeypatch.setattr(mod, "_reviewed_hashes", lambda **_kwargs: {body["manifest_sha256"]})
    return body


def signed_review(eligibility):
    review = json.loads((ROOT / "docs/cot-187-semantic-review-2026-11-20.json").read_text())
    review["inputs"]["eligibility_manifest_sha256"] = eligibility["manifest_sha256"]
    review.pop("manifest_sha256", None)
    review["manifest_sha256"] = hashlib.sha256(canonical(review)).hexdigest()
    return review


def reviewed_main_sources():
    """Use the tracked, fingerprint-bound review instead of an ignored cache file."""
    review = json.loads((ROOT / "docs/cot-187-semantic-review-2026-11-20.json").read_text())
    return [{"key": row["key"], "type": row["idea_type"],
             "fingerprint": row["source_fingerprint"]}
            for row in review["items"] if row["idea_type"] == "main"]


def test_manifest_builds_fixed_30_key_cohorts_and_preserves_server_family_contract(monkeypatch):
    mains = reviewed_main_sources()[:31]
    keys = {x["key"]: x["fingerprint"] for x in mains}
    eligibility = fake_eligibility(keys, monkeypatch)
    review = signed_review(eligibility)
    rows = [{"key": k, "type": "main", "fingerprint": fp, "symbol": "EURUSD"}
            for k, fp in keys.items()]
    index = {"scanned_at": "2026-11-20T00:00:00Z", "ideas": rows}
    inbox = {"scanned_at": "2026-11-20T00:01:00Z", "ideas": [
        {"key": r["key"], "type": "main", "sampling_eligible": True} for r in rows]}
    main = json.loads((ROOT / "docs/main-batch-manifest-2026-11-20.json").read_text())
    args = dict(eligibility=eligibility, review=review, index=index, inbox=inbox,
                store={"ideas": {}}, main_manifest=main, index_sha256="b"*64,
                store_sha256="c"*64, scanned_at=inbox["scanned_at"],
                prepared_at="2026-11-20T00:02:00Z")
    manifest = builder.build_manifest(**args)
    again = builder.build_manifest(**args)
    assert manifest["manifest_sha256"] == again["manifest_sha256"]
    assert manifest["selection"]["seed"] == builder.SEED
    assert manifest["selection"]["batch_size"] == 30
    assert manifest["selection"]["parallel"] == manifest["plan_settings"]["parallel"] == 1
    assert [len(x["keys"]) for x in manifest["batches"]] == [30, 1]
    assert len(set(k for b in manifest["batches"] for k in b["keys"])) == 31
    assert all(f.startswith("main_") and f.endswith(hashlib.sha256(k.encode()).hexdigest()[:12])
               for b in manifest["batches"] for k, f in b["family_ids"].items())
    assert manifest["source_bindings"]["eligibility_manifest_sha256"] == eligibility["manifest_sha256"]


def test_manifest_fail_closes_on_index_fingerprint_or_live_inbox_drift(monkeypatch):
    source = reviewed_main_sources()[0]
    key, fp = source["key"], source["fingerprint"]
    eligibility = fake_eligibility({key: fp}, monkeypatch)
    review = signed_review(eligibility)
    main = json.loads((ROOT / "docs/main-batch-manifest-2026-11-20.json").read_text())
    kwargs = dict(eligibility=eligibility, review=review, inbox={"ideas":[{"key":key,"type":"main","sampling_eligible":True}]},
                  store={"ideas":{}}, main_manifest=main, index_sha256="b"*64,store_sha256="c"*64,
                  scanned_at="now",prepared_at="now")
    with __import__("pytest").raises(RuntimeError, match="fingerprint"):
        builder.build_manifest(index={"ideas":[{"key":key,"type":"main","fingerprint":"0"*64,"symbol":"EURUSD"}]},**kwargs)
    with __import__("pytest").raises(RuntimeError, match="not currently sampling-eligible"):
        builder.build_manifest(index={"ideas":[{"key":key,"type":"main","fingerprint":fp,"symbol":"EURUSD"}]},
            inbox={"ideas":[{"key":key,"type":"main","sampling_eligible":False}]},**{k:v for k,v in kwargs.items() if k!="inbox"})


def test_manifest_checks_fingerprint_then_skips_imported_or_reserved_before_sampling_gate(monkeypatch):
    mains = reviewed_main_sources()[:3]
    imported, reserved, pending = mains
    selected = {row["key"]: row["fingerprint"] for row in mains}
    eligibility = fake_eligibility(selected, monkeypatch)
    review = signed_review(eligibility)
    index = {"ideas": [{"key": row["key"], "type": "main",
                        "fingerprint": row["fingerprint"], "symbol": "EURUSD"}
                       for row in mains]}
    inbox = {"ideas": [
        {"key": imported["key"], "type": "main", "sampling_eligible": False},
        {"key": reserved["key"], "type": "main", "sampling_eligible": False},
        {"key": pending["key"], "type": "main", "sampling_eligible": True},
    ]}
    prior = {"schema_version": 1, "sequence": 1, "manifest_id": "cot-main-001-test",
             "coordinator_namespace": "cot-main-001-test", "batches": [{"keys": [reserved["key"]]}]}
    prior["manifest_sha256"] = hashlib.sha256(canonical(prior)).hexdigest()
    main_manifest = json.loads((ROOT / "docs/main-batch-manifest-2026-11-20.json").read_text())
    built = builder.build_manifest(
        eligibility=eligibility, review=review, index=index, inbox=inbox,
        store={"ideas": {imported["key"]: {"imported_at": "already"}}},
        main_manifest=main_manifest, existing_manifests=[prior],
        index_sha256="b" * 64, store_sha256="c" * 64, scanned_at="now",
        prepared_at="2026-11-20T00:02:00Z")
    assert built["sequence"] == 2
    assert built["selection"]["total"] == 1
    assert [key for batch in built["batches"] for key in batch["keys"]] == [pending["key"]]

    bad_index = copy.deepcopy(index)
    bad_index["ideas"][0]["fingerprint"] = "0" * 64
    with __import__("pytest").raises(RuntimeError, match="fingerprint"):
        builder.build_manifest(
            eligibility=eligibility, review=review, index=bad_index, inbox=inbox,
            store={"ideas": {imported["key"]: {"imported_at": "already"}}},
            main_manifest=main_manifest, existing_manifests=[prior],
            index_sha256="b" * 64, store_sha256="c" * 64, scanned_at="now",
            prepared_at="2026-11-20T00:02:00Z")


def test_manifest_skips_only_native_source_bound_retail_gate(monkeypatch):
    from fx.inbox import retail_dependency
    mains = reviewed_main_sources()[:2]
    keys = {row["key"]: row["fingerprint"] for row in mains}
    eligibility = fake_eligibility(keys, monkeypatch)
    review = signed_review(eligibility)
    first, second = mains
    first_gate = eligibility["entries"][first["key"]]
    packet = {"ideas": [{"id": row["key"].rsplit(":", 1)[1], "core": {}, "rules": []}
                       for row in mains], "evidence": []}
    monkeypatch.setattr(retail_dependency, "classify", lambda idea, _packet: {
        "blocked": True, "label": retail_dependency.LABEL,
        "source_fingerprint": first_gate["source_fingerprint"],
        "source_requirement_sha256": first_gate["source_requirement_sha256"],
    } if idea["id"] == first["key"].rsplit(":", 1)[1] else None)
    rows = [{"key": row["key"], "type": "main", "fingerprint": row["fingerprint"],
             "symbol": "EURUSD", "sha": "packet-sha"} for row in mains]
    native_retail = {"blocked": True, "label": retail_dependency.LABEL,
                     "source_fingerprint": first_gate["source_fingerprint"],
                     "source_requirement_sha256": first_gate["source_requirement_sha256"]}
    inbox = {"ideas": [
        {"key": first["key"], "type": "main", "sampling_eligible": False,
         "dependency": native_retail},
        {"key": second["key"], "type": "main", "sampling_eligible": True},
    ]}
    main = json.loads((ROOT / "docs/main-batch-manifest-2026-11-20.json").read_text())
    kwargs = dict(eligibility=eligibility, review=review,
                  index={"ideas": rows, "packets": {"packet-sha": packet}}, inbox=inbox,
                  store={"ideas": {}}, main_manifest=main, index_sha256="b"*64,
                  store_sha256="c"*64, scanned_at="now", prepared_at="now")
    manifest = builder.build_manifest(**kwargs)
    assert manifest["selection"]["total"] == 1
    assert manifest["batches"][0]["keys"] == [second["key"]]

    # A generic/non-source-bound block cannot be silently treated as an
    # independent retail exclusion.
    kwargs["inbox"] = {"ideas": [
        {"key": first["key"], "type": "main", "sampling_eligible": False,
         "dependency": {"blocked": True, "label": retail_dependency.LABEL}},
        inbox["ideas"][1],
    ]}
    with __import__("pytest").raises(RuntimeError, match="not currently sampling-eligible"):
        builder.build_manifest(**kwargs)


def test_prepare_returns_empty_without_writing_when_no_verified_keys(monkeypatch,tmp_path):
    from fx.inbox import cot_eligibility as mod
    index=tmp_path/"index.json";store=tmp_path/"store.json";out=tmp_path/"docs"
    index.write_text(json.dumps({"scanned_at":"fixture","ideas":[]}));store.write_text(json.dumps({"ideas":{}}))
    called=[]
    result=builder.prepare(eligibility_path=ROOT/"config/cot/eligibility-history/9c6af5d82c5c5f4b8ffea27e705ee9bcc5c2ff0552372c79b851e07077cfeed7.json", review_path=ROOT/"docs/cot-187-semantic-review-2026-11-20.json",
        index_path=index,store_path=store,manifest_root=out,formal_root=tmp_path,
        api=lambda route:(called.append(route),{"scanned_at":"fixture","ideas":[]})[1])
    assert result["prepared"] is False and result["count"]==0
    assert called==["/api/inbox"]
    assert not list(out.glob("cot-main-batch-*.json"))


def make_registered_manifest(docs, sequence, eligibility_prefix):
    manifest_id=f"cot-main-{sequence:03d}-{eligibility_prefix}"
    body={"schema_version":1,"sequence":sequence,"manifest_id":manifest_id,
          "coordinator_namespace":manifest_id,"source_bindings":{"eligibility_manifest_sha256":eligibility_prefix+"0"*52},
          "batches":[]}
    body["manifest_sha256"]=hashlib.sha256(canonical(body)).hexdigest()
    path=docs/f"cot-main-batch-{sequence:03d}-{body['manifest_sha256'][:12]}.json"
    path.write_text(json.dumps(body))
    return path,body


def _signed_manifest(docs, body):
    body = copy.deepcopy(body)
    body["manifest_sha256"] = hashlib.sha256(canonical(body)).hexdigest()
    path = docs / f"cot-main-batch-{body['sequence']:03d}-{body['manifest_sha256'][:12]}.json"
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n")
    return path, body


def make_aggregate_fixture(docs):
    eligibility = "e" * 64
    groups = [3, 27, 6, 8]
    parents = []
    key_rows = []
    for sequence, count in enumerate(groups, 1):
        namespace = f"cot-main-{sequence:03d}-{eligibility[:12]}"
        bindings = {"eligibility_manifest_sha256": eligibility,
                    "semantic_review_sha256": "s" * 64, "source_index_sha256": "i" * 64,
                    "strategy_store_sha256": "t" * 64}
        keys = [f"key-{sequence}-{i}" for i in range(count)]
        snapshots = {key: {"fingerprint": hashlib.sha256(key.encode()).hexdigest(),
                           "index_symbol": "EURUSD", "family_id": f"family-{key}"}
                     for key in keys}
        families = {key: snapshots[key]["family_id"] for key in keys}
        batch = {"number": 1, "keys": keys, "family_ids": families,
                 "idea_snapshots": snapshots}
        batch["sha256"] = hashlib.sha256(canonical(batch)).hexdigest()
        path, parent = _signed_manifest(docs, {"schema_version": 1, "sequence": sequence,
            "manifest_id": namespace, "coordinator_namespace": namespace,
            "source_bindings": bindings, "plan_settings": {"parallel": 1, "max_items": 30},
            "batches": [batch]})
        parents.append({"sequence": sequence, "manifest_id": namespace,
            "manifest_sha256": parent["manifest_sha256"], "filename": path.name,
            "keys": keys, "source_bindings": bindings})
        key_rows.extend((key, families[key], snapshots[key]) for key in keys)
    ordered = [row[0] for row in key_rows]
    aggregate_batches = []
    for number, section in enumerate((key_rows[:30], key_rows[30:]), 1):
        keys = [row[0] for row in section]
        batch = {"number": number, "keys": keys,
                 "family_ids": {row[0]: row[1] for row in section},
                 "idea_snapshots": {row[0]: row[2] for row in section}}
        batch["sha256"] = hashlib.sha256(canonical(batch)).hexdigest()
        aggregate_batches.append(batch)
    namespace = f"cot-main-005-{eligibility[:12]}"
    aggregate, data = _signed_manifest(docs, {"schema_version": 1, "sequence": 5,
        "manifest_id": namespace, "coordinator_namespace": namespace,
        "source_bindings": {"eligibility_manifest_sha256": eligibility},
        "supersedes": {"must_be_unstarted_at_first_dispatch": True,
            "source_manifests": parents, "unique_key_count": 44, "keyset": ordered},
        "batches": aggregate_batches})
    return parents, ordered, aggregate, data


def test_cot_queue_runs_registered_manifests_in_sequence_and_separate_checkpoints(tmp_path):
    docs=tmp_path/"docs";docs.mkdir();formal=tmp_path/"formal"
    first_path,first=make_registered_manifest(docs,1,"a"*12)
    second_path,second=make_registered_manifest(docs,2,"b"*12)
    calls=[]
    def child(args):
        ns=args[args.index("--namespace")+1]
        path=args[args.index("--manifest-path")+1]
        data=json.loads(pathlib.Path(path).read_text())
        calls.append((ns,pathlib.Path(path).name,args))
        state=formal/".cache"/(ns+"-coordinator")/"checkpoint.json";state.parent.mkdir(parents=True,exist_ok=True)
        state.write_text(json.dumps({"manifest_sha256":data["manifest_sha256"],"active_batch":None,"next_batch":1}))
        return 0
    result=scheduler.run_registered(docs=docs,formal_root=formal,tracked_fn=lambda _p:True,
                                    child_run=child)
    assert [x[0] for x in calls]==[first["manifest_id"],second["manifest_id"]]
    assert all("--wait-for-queue" in x[2] for x in calls)
    assert result["registered_count"]==2 and result["pending"] is None


def test_coalesced_cot_registration_skips_parents_and_resumes_aggregate_only(tmp_path):
    docs = tmp_path / "docs"; docs.mkdir(); formal = tmp_path / "formal"
    parents, _keys, aggregate_path, aggregate = make_aggregate_fixture(docs)
    scheduler.COALESCED_PARENTS = tuple((x["sequence"], x["filename"], x["manifest_sha256"])
                                        for x in parents)
    rows = scheduler.registered_manifests(docs=docs, tracked_fn=lambda _p: True)
    assert scheduler.validate_supersession(rows) == {f"cot-main-{i:03d}-{'e'*12}" for i in range(1, 5)}
    calls, preflights = [], []
    def child(args):
        ns = args[args.index("--namespace") + 1]
        calls.append(ns)
        state = formal / ".cache" / (ns + "-coordinator") / "checkpoint.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"manifest_sha256": aggregate["manifest_sha256"],
                                     "active_batch": None, "next_batch": 3}))
        return 0
    result = scheduler.run_registered(docs=docs, formal_root=formal,
        tracked_fn=lambda _p: True, child_run=child,
        supersession_preflight=lambda data: preflights.append(data["manifest_id"]))
    assert calls == [aggregate["manifest_id"]]
    assert preflights == [aggregate["manifest_id"]]
    assert result["pending"] is None
    # Restart sees the aggregate checkpoint as complete and never re-dispatches or
    # repeats the destructive first-run eligibility check.
    again = scheduler.run_registered(docs=docs, formal_root=formal,
        tracked_fn=lambda _p: True, child_run=lambda args: calls.append("unexpected") or 0,
        supersession_preflight=lambda data: preflights.append("unexpected"))
    assert again["pending"] is None and calls == [aggregate["manifest_id"]]
    assert preflights == [aggregate["manifest_id"]]


def test_coalesced_registration_fails_closed_if_parent_started(tmp_path):
    docs = tmp_path / "docs"; docs.mkdir(); formal = tmp_path / "formal"
    parents, _keys, _path, _aggregate = make_aggregate_fixture(docs)
    old_state = formal / ".cache" / (parents[0]["manifest_id"] + "-coordinator")
    old_state.mkdir(parents=True); (old_state / "checkpoint.json").write_text("{}")
    dispatched = []
    with __import__("pytest").raises(RuntimeError, match="still-unstarted"):
        scheduler.assert_unstarted_aggregate(_aggregate, formal_root=formal,
            preflight=lambda _data: dispatched.append(True) or (_ for _ in ()).throw(
                RuntimeError("still-unstarted check failed")))
    assert dispatched == [True]


def test_direct_old_cot_cli_is_rejected_after_committed_aggregate(tmp_path, monkeypatch):
    repo = tmp_path / "repo"; docs = repo / "docs"; docs.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "fixture@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=repo, check=True)
    parents, _keys, aggregate_path, aggregate = make_aggregate_fixture(docs)
    monkeypatch.setattr(coordinator, "COALESCED_COT_PARENTS", tuple(
        (x["sequence"], x["filename"], x["manifest_sha256"]) for x in parents))
    subprocess.run(["git", "add", "docs"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "commit aggregate fixture"], cwd=repo, check=True)
    monkeypatch.setattr(coordinator, "ROOT", repo)
    monkeypatch.setattr(coordinator, "NAMESPACE", parents[0]["manifest_id"])
    monkeypatch.setattr(coordinator, "MANIFEST", docs / parents[0]["filename"])
    old_manifest = json.loads(coordinator.MANIFEST.read_text())
    with __import__("pytest").raises(RuntimeError, match="was superseded"):
        coordinator.verify_cot_registration_not_superseded(old_manifest)
    # Direct aggregate use independently validates the committed parent union.
    monkeypatch.setattr(coordinator, "NAMESPACE", aggregate["manifest_id"])
    monkeypatch.setattr(coordinator, "MANIFEST", aggregate_path)
    coordinator.verify_cot_registration_not_superseded(aggregate)
    monkeypatch.setattr(coordinator, "FORMAL_ROOT", tmp_path / "formal")
    monkeypatch.setattr(coordinator, "json_request", lambda route: {"plan": None, "last": None})
    coordinator.verify_aggregate_first_dispatch_unstarted(aggregate)
    store_path = coordinator.FORMAL_ROOT / "strategies" / "_收件庫.json"
    store_path.parent.mkdir(parents=True)
    store_path.write_text(json.dumps({"ideas": {aggregate["batches"][0]["keys"][0]: {}}}))
    with __import__("pytest").raises(RuntimeError, match="already imported"):
        coordinator.verify_aggregate_first_dispatch_unstarted(aggregate)


def test_scheduler_requires_manifest_bytes_to_match_head_not_merely_git_index(tmp_path, monkeypatch):
    repo=tmp_path/"repo"; docs=repo/"docs"; docs.mkdir(parents=True)
    subprocess.run(["git","init","-q"],cwd=repo,check=True)
    subprocess.run(["git","config","user.email","fixture@example.invalid"],cwd=repo,check=True)
    subprocess.run(["git","config","user.name","Fixture"],cwd=repo,check=True)
    first_path,first=make_registered_manifest(docs,1,"a"*12)
    subprocess.run(["git","add",str(first_path.relative_to(repo))],cwd=repo,check=True)
    subprocess.run(["git","commit","-qm","register first fixture"],cwd=repo,check=True)
    monkeypatch.setattr(scheduler,"ROOT",repo)

    assert scheduler._tracked(first_path) is True
    assert [row[2]["manifest_id"] for row in scheduler.registered_manifests(docs=docs)] == [first["manifest_id"]]

    second_path,_second=make_registered_manifest(docs,2,"b"*12)
    subprocess.run(["git","add",str(second_path.relative_to(repo))],cwd=repo,check=True)
    assert scheduler._tracked(second_path) is False
    # A staged edit to a previously committed manifest is also not a release.
    edited=json.loads(first_path.read_text())
    edited["operator_note"]="staged-only"
    edited.pop("manifest_sha256",None)
    edited["manifest_sha256"]=hashlib.sha256(canonical(edited)).hexdigest()
    first_path.write_text(json.dumps(edited,ensure_ascii=False,indent=2))
    subprocess.run(["git","add",str(first_path.relative_to(repo))],cwd=repo,check=True)
    assert scheduler._tracked(first_path) is False
    assert scheduler.registered_manifests(docs=docs) == []


def test_shared_dispatch_lock_yields_to_main_then_acquires_for_cot(tmp_path,monkeypatch):
    path=tmp_path/"shared.lock"
    monkeypatch.setattr(coordinator,"GLOBAL_COORDINATOR_LOCK",path)
    checks=[];locks=[];sleeps=[]
    def queue_check():
        checks.append(1)
        if len(checks)==1:raise RuntimeError("main checkpoint incomplete")
    def flock(_handle,_flags):
        locks.append(1)
        if len(locks)==1:raise BlockingIOError
    handle=coordinator.acquire_global_dispatch_lock(namespace="cot-main-001-aaaaaaaaaaaa",wait_for_queue=True,
        poll_seconds=3,queue_check=queue_check,flock_fn=flock,sleep_fn=lambda n:sleeps.append(n))
    assert not handle.closed
    handle.close()
    assert len(checks)==4 and len(locks)==2 and sleeps==[3,3]


def test_cot_namespace_uses_own_checkpoint_and_waits_for_main_completion(tmp_path,monkeypatch):
    docs=tmp_path/"docs";docs.mkdir();formal=tmp_path/"formal"
    namespace="cot-main-001-aaaaaaaaaaaa"
    data={"schema_version":1,"manifest_id":namespace,"coordinator_namespace":namespace,"batches":[]}
    data["manifest_sha256"]=hashlib.sha256(canonical(data)).hexdigest()
    path=docs/"cot-main-batch-001-aaaaaaaaaaaa.json";path.write_text(json.dumps(data))
    main_path=docs/"main-batch-manifest-2026-11-20.json"
    main={"manifest_sha256":"msha","batches":[{},{}]};main_path.write_text(json.dumps(main))
    monkeypatch.setattr(coordinator,"ROOT",tmp_path)
    monkeypatch.setattr(coordinator,"FORMAL_ROOT",formal)
    coordinator.configure_namespace(namespace,path)
    assert coordinator.STATE_DIR==formal/".cache"/(namespace+"-coordinator")
    assert coordinator.CHECKPOINT==coordinator.STATE_DIR/"checkpoint.json"
    assert coordinator.REPORTS==formal/"reports"/(namespace+"-reports")
    cp=formal/".cache/main-batch-coordinator/checkpoint.json";cp.parent.mkdir(parents=True)
    cp.write_text(json.dumps({"manifest_sha256":"msha","active_batch":{"plan_id":"p"},"next_batch":3}))
    with __import__("pytest").raises(RuntimeError,match="original main"):
        coordinator.verify_main_manifest_completed()
    cp.write_text(json.dumps({"manifest_sha256":"msha","active_batch":None,"next_batch":3}))
    coordinator.verify_main_manifest_completed()


def test_second_round_cli_once_accepts_separate_supplemental_report_namespace(monkeypatch,tmp_path):
    calls=[]
    monkeypatch.setattr(tracker,"run_tracker",lambda **kw:(calls.append(kw),0)[1])
    monkeypatch.setattr(sys,"argv",["tracker","--once","--poll-seconds","7","--reports-dir",str(tmp_path/"reports"),"--state-dir",str(tmp_path/"state")])
    assert tracker.main()==0
    assert calls==[{"follow":False,"poll_seconds":7}]
    assert tracker.REPORTS==tmp_path/"reports"
    assert tracker.STATE_DIR==tmp_path/"state"
    assert tracker.LOCK_FILE==tmp_path/"state/second-round-tracker.lock"


def test_second_round_cli_once_selects_matching_supplemental_namespace(monkeypatch,tmp_path):
    import types
    calls=[]
    namespace="cot-main-002-aaaaaaaaaaaa"
    reports=tmp_path/"reports";state=tmp_path/"state"
    coordinator=types.SimpleNamespace(REPORTS=reports,STATE_DIR=state)
    coordinator.configure_namespace=lambda ns,path:calls.append((ns,path))
    monkeypatch.setitem(sys.modules,"main_batch_coordinator",coordinator)
    monkeypatch.setattr(tracker,"run_tracker",lambda **kw:(calls.append(kw),0)[1])
    manifest=tmp_path/"manifest.json"
    monkeypatch.setattr(sys,"argv",["tracker","--once","--namespace",namespace,
        "--manifest-path",str(manifest),"--poll-seconds","9"])
    assert tracker.main()==0
    assert calls[0]==(namespace,manifest)
    assert calls[1]=={"follow":False,"poll_seconds":9}
    assert tracker.REPORTS==reports and tracker.STATE_DIR==state
    assert tracker.LOCK_FILE==state/"second-round-tracker.lock"


@pytest.mark.parametrize("console_owner_active", [False, True])
def test_second_round_follow_always_rejects_without_lock_or_dispatch(
        monkeypatch, tmp_path, console_owner_active):
    import types
    namespace = "cot-main-002-aaaaaaaaaaaa"
    configured = []
    coordinator = types.SimpleNamespace(
        configure_namespace=lambda *args: configured.append(args),
        console_owner_active=lambda: console_owner_active)
    monkeypatch.setitem(sys.modules, "main_batch_coordinator", coordinator)
    monkeypatch.setattr(tracker, "run_tracker",
        lambda **_kw: pytest.fail("--follow must never dispatch a detached tracker"))
    manifest = tmp_path / "manifest.json"
    state = tmp_path / "state"
    monkeypatch.setattr(sys, "argv", ["tracker", "--follow", "--namespace", namespace,
        "--manifest-path", str(manifest), "--state-dir", str(state)])
    with pytest.raises(SystemExit) as exc:
        tracker.main()
    assert exc.value.code == 2
    assert configured == []
    assert not state.exists()


def test_registered_cot_cli_is_read_only_unless_preflight_and_follow_never_runs(
        monkeypatch, capsys):
    rows = [(1, pathlib.Path("registered.json"),
             {"manifest_id": "cot-main-001", "coordinator_namespace": "cot-main-001"})]
    monkeypatch.setattr(scheduler, "registered_manifests", lambda: rows)
    monkeypatch.setattr(scheduler, "validate_supersession", lambda _rows: set())
    monkeypatch.setattr(scheduler, "run_registered",
        lambda **_kwargs: pytest.fail("CLI must not invoke legacy dispatch runner"))
    monkeypatch.setattr(sys, "argv", ["registered-cot", "--preflight"])
    assert scheduler.main() == 0
    assert '"registered_count": 1' in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["registered-cot", "--follow"])
    with pytest.raises(SystemExit) as exc:
        scheduler.main()
    assert exc.value.code == 2
    assert "控制台 scheduler" in capsys.readouterr().err


def test_registered_cot_internal_runner_has_no_resident_mode_or_implicit_child():
    with pytest.raises(RuntimeError, match="persistent supplemental dispatch"):
        scheduler.run_registered(follow=True, child_run=lambda _args: pytest.fail("must not dispatch"))
    with pytest.raises(RuntimeError, match="owned by the console"):
        scheduler.run_registered(child_run=None)
