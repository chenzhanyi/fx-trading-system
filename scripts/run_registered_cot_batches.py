#!/usr/bin/env python3
"""Run tracked, signed COT supplemental manifests in registration order.

The child coordinator owns the shared main/COT dispatch lock and per-manifest checkpoint.
This scheduler never writes a manifest, checkpoint, strategy, or report itself. It keeps
one detached second-round tracker per released COT namespace; main tracking remains owned
by the original main tracker.
"""
from __future__ import annotations
import argparse
import json
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
FORMAL_ROOT = pathlib.Path("/Users/mac/Projects/外匯交易系統")
DOCS = ROOT / "docs"
COORDINATOR = ROOT / "scripts/main_batch_coordinator.py"
TRACKER = ROOT / "scripts/track_main_batch_second_round.py"
COALESCED_PARENTS = (
    (1, "cot-main-batch-001-7af9f629076f.json", "7af9f629076ffa4a88415cd0f191b9130ea122f256772f864e74b6cc760191f8"),
    (2, "cot-main-batch-002-c687dacfeb41.json", "c687dacfeb4110979b9e926624f95acfd895b943705004f333590b7cc2672026"),
    (3, "cot-main-batch-003-66ec7d72ca6f.json", "66ec7d72ca6fdc3114835443a544cabee5e1815086d21134a47322f9de0daab4"),
    (4, "cot-main-batch-004-942711fd0d7c.json", "942711fd0d7cd9beee663c38e32dd8feaeee788b2c06112b5b4a6a3b261fb44b"),
)


def _tracked(path):
    candidate = pathlib.Path(path).absolute()
    root = ROOT.resolve()
    try:
        rel = candidate.relative_to(root).as_posix()
    except ValueError:
        return False
    if candidate.is_symlink() or not candidate.is_file():
        return False
    result = subprocess.run(["git", "cat-file", "blob", f"HEAD:{rel}"], cwd=ROOT,
                            capture_output=True)
    if result.returncode != 0:
        return False
    try:
        return candidate.read_bytes() == result.stdout
    except OSError:
        return False


def registered_manifests(*, docs=DOCS, tracked_fn=_tracked):
    rows=[]
    for path in pathlib.Path(docs).glob("cot-main-batch-*.json"):
        if not tracked_fn(path):
            continue
        data=json.loads(path.read_text(encoding="utf-8"))
        stated=data.get("manifest_sha256")
        body=dict(data);body.pop("manifest_sha256",None)
        import hashlib
        actual=hashlib.sha256(json.dumps(body,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
        if stated!=actual:
            raise RuntimeError(f"registered COT manifest hash mismatch: {path.name}")
        expected_id=f"cot-main-{int(data.get('sequence',0)):03d}-{data.get('source_bindings',{}).get('eligibility_manifest_sha256','')[:12]}"
        if data.get("manifest_id")!=expected_id or data.get("coordinator_namespace")!=expected_id:
            raise RuntimeError(f"registered COT manifest identity mismatch: {path.name}")
        if path.name != f"cot-main-batch-{data['sequence']:03d}-{stated[:12]}.json":
            raise RuntimeError(f"registered COT manifest filename mismatch: {path.name}")
        rows.append((data["sequence"],path,data))
    rows.sort(key=lambda x:x[0])
    if [x[0] for x in rows] != list(range(1,len(rows)+1)):
        raise RuntimeError("COT manifest registrations must be contiguous and in original sequence order")
    return rows


def validate_supersession(manifests):
    """Validate an aggregate registration against the exact immutable parents."""
    by_id = {row[2]["manifest_id"]: row for row in manifests}
    superseded = set()
    for _sequence, _path, aggregate in manifests:
        spec = aggregate.get("supersedes")
        if not spec:
            continue
        if (aggregate.get("sequence") != 5 or spec.get("unique_key_count") != 44
                or spec.get("must_be_unstarted_at_first_dispatch") is not True):
            raise RuntimeError("invalid COT coalescing registration")
        parents = spec.get("source_manifests")
        if not isinstance(parents, list) or len(parents) != 4:
            raise RuntimeError("coalescing manifest must name exactly four parents")
        if [(row.get("sequence"), row.get("filename"), row.get("manifest_sha256"))
                for row in parents] != list(COALESCED_PARENTS):
            raise RuntimeError("coalescing manifest does not pin the four approved registrations")
        exact_keys = {}
        for expected_sequence, parent in enumerate(parents, 1):
            found = by_id.get(parent.get("manifest_id"))
            if not found:
                raise RuntimeError("coalescing parent registration is missing")
            _seq, path, data = found
            if (_seq != expected_sequence or path.name != parent.get("filename")
                    or data.get("manifest_sha256") != parent.get("manifest_sha256")
                    or data.get("source_bindings") != parent.get("source_bindings")):
                raise RuntimeError("coalescing parent immutable binding mismatch")
            keys = [key for batch in data.get("batches", []) for key in batch.get("keys", [])]
            if keys != parent.get("keys"):
                raise RuntimeError("coalescing parent key list mismatch")
            for batch in data.get("batches", []):
                for key in batch.get("keys", []):
                    exact_keys[key] = (batch["family_ids"][key], batch["idea_snapshots"][key])
            superseded.add(data["manifest_id"])
        aggregate_keys = {}
        for batch in aggregate.get("batches", []):
            for key in batch.get("keys", []):
                aggregate_keys[key] = (batch["family_ids"][key], batch["idea_snapshots"][key])
        if len(exact_keys) != 44 or aggregate_keys != exact_keys:
            raise RuntimeError("aggregate must preserve exact parent keys, families and snapshots")
        if [len(batch.get("keys", [])) for batch in aggregate.get("batches", [])] != [30, 14]:
            raise RuntimeError("aggregate COT cohorts must be exactly 30 + 14")
    return superseded


def assert_unstarted_aggregate(data, *, formal_root=FORMAL_ROOT, preflight=None):
    """Fail closed if any parent was touched before this aggregate's first run."""
    spec = data["supersedes"]
    if preflight is not None:
        preflight(data)
        return
    root = pathlib.Path(formal_root)
    for parent in spec["source_manifests"]:
        namespace = parent["manifest_id"]
        state = root / ".cache" / f"{namespace}-coordinator"
        if any((state / name).exists() for name in ("checkpoint.json", "run.log")):
            raise RuntimeError(f"superseded COT registration has execution state: {namespace}")
        if (root / "reports" / f"{namespace}-reports").exists():
            raise RuntimeError(f"superseded COT registration has reports: {namespace}")
    # Detect generated/imported members even if an old process lost its checkpoint.
    store_path = root / "strategies" / "_收件庫.json"
    if store_path.exists():
        store = json.loads(store_path.read_text(encoding="utf-8")).get("ideas", {})
        started = sorted(set(spec.get("keyset", [])) & set(store))
        if started:
            raise RuntimeError("superseded COT members already imported: " + ",".join(started))
    # A live or last native plan is an additional receipt source for uncertain POSTs.
    from main_batch_coordinator import json_request
    plans = json_request("/api/inbox/plan")
    expected = set(spec.get("keyset", []))
    for plan in (plans.get("plan"), plans.get("last")):
        if isinstance(plan, dict) and any(item.get("key") in expected for item in plan.get("items", [])):
            raise RuntimeError("superseded COT members appear in a native plan receipt")



def _tracker_lock_busy(namespace, formal_root=FORMAL_ROOT):
    import fcntl
    state = pathlib.Path(formal_root) / ".cache" / f"{namespace}-coordinator"
    state.mkdir(parents=True, exist_ok=True)
    with (state / "second-round-tracker.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def start_tracker(args, *, formal_root=FORMAL_ROOT, popen=subprocess.Popen):
    """Start one detached R2 tracker for a released supplemental namespace."""
    namespace = args[args.index("--namespace") + 1]
    if _tracker_lock_busy(namespace, formal_root=formal_root):
        return None
    state = pathlib.Path(formal_root) / ".cache" / f"{namespace}-coordinator"
    state.mkdir(parents=True, exist_ok=True)
    log = (state / "second-round-tracker.log").open("ab")
    try:
        return popen([sys.executable, str(TRACKER), *args], cwd=ROOT,
                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                     start_new_session=True)
    finally:
        log.close()


def _ensure_supplemental_trackers(manifests, processes, *, formal_root=FORMAL_ROOT,
                                  tracker_start=None):
    start = tracker_start or (lambda args: start_tracker(args, formal_root=formal_root))
    superseded = validate_supersession(manifests)
    for _sequence, manifest_path, data in manifests:
        namespace = data["coordinator_namespace"]
        if namespace == "main" or namespace in superseded:
            continue
        process = processes.get(namespace)
        if process is not None and process.poll() is None:
            continue
        args = ["--follow", "--namespace", namespace, "--manifest-path", str(manifest_path)]
        processes[namespace] = start(args)

def completed_checkpoint(data, formal_root=FORMAL_ROOT):
    path=pathlib.Path(formal_root)/".cache"/(data["coordinator_namespace"]+"-coordinator")/"checkpoint.json"
    if not path.is_file():return False
    cp=json.loads(path.read_text(encoding="utf-8"))
    return (cp.get("manifest_sha256")==data["manifest_sha256"] and cp.get("active_batch") is None
            and cp.get("next_batch",1)>len(data.get("batches") or []))


def run_registered(*, docs=DOCS, formal_root=FORMAL_ROOT, tracked_fn=_tracked,
                   child_run=None, follow=False, poll_seconds=60, sleep_fn=time.sleep,
                   tracker_start=None, supersession_preflight=None):
    run_child=child_run or (lambda args: subprocess.run([sys.executable,str(COORDINATOR),*args],cwd=ROOT).returncode)
    ran=[]
    tracker_processes = {}
    while True:
        manifests=registered_manifests(docs=docs,tracked_fn=tracked_fn)
        superseded = validate_supersession(manifests)
        _ensure_supplemental_trackers(manifests, tracker_processes, formal_root=formal_root,
                                      tracker_start=tracker_start)
        pending=[row for row in manifests if row[2]["manifest_id"] not in superseded
                 and not completed_checkpoint(row[2],formal_root=formal_root)]
        if pending:
            _sequence,path,data=pending[0]
            if tracked_fn is _tracked and not _tracked(path):
                raise RuntimeError("only tracked immutable COT manifests can be run")
            if data.get("supersedes") and not (pathlib.Path(formal_root) / ".cache" /
                    f"{data['coordinator_namespace']}-coordinator" / "checkpoint.json").exists():
                assert_unstarted_aggregate(data, formal_root=formal_root,
                                           preflight=supersession_preflight)
            args=["--run","--namespace",data["coordinator_namespace"],"--manifest-path",str(path),
                  "--manifest-sha256",data["manifest_sha256"],"--wait-for-queue","--poll-seconds",str(max(1,poll_seconds))]
            code=run_child(args)
            if code==0:
                ran.append(data["manifest_id"])
                continue
            if not follow:
                return {"ran":ran,"pending":data["manifest_id"],"exit_code":code}
            sleep_fn(max(1,poll_seconds))
            continue
        if not follow:
            return {"ran":ran,"pending":None,"registered_count":len(manifests)}
        sleep_fn(max(1,poll_seconds))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--follow",action="store_true",help="poll for newly committed COT manifests")
    parser.add_argument("--poll-seconds",type=int,default=60)
    args=parser.parse_args()
    if args.follow:
        raise RuntimeError("persistent COT follow is owned by the console scheduler; use console batch controls")
    result=run_registered(follow=False,poll_seconds=args.poll_seconds)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if result.get("exit_code",0)==0 else 2

if __name__=="__main__":raise SystemExit(main())
