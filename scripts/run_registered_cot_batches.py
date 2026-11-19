#!/usr/bin/env python3
"""Run tracked, signed COT supplemental manifests in registration order.

The child coordinator owns the shared main/COT dispatch lock and per-manifest checkpoint.
This scheduler never writes a manifest, checkpoint, strategy, or report itself.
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


def completed_checkpoint(data, formal_root=FORMAL_ROOT):
    path=pathlib.Path(formal_root)/".cache"/(data["coordinator_namespace"]+"-coordinator")/"checkpoint.json"
    if not path.is_file():return False
    cp=json.loads(path.read_text(encoding="utf-8"))
    return (cp.get("manifest_sha256")==data["manifest_sha256"] and cp.get("active_batch") is None
            and cp.get("next_batch",1)>len(data.get("batches") or []))


def run_registered(*, docs=DOCS, formal_root=FORMAL_ROOT, tracked_fn=_tracked,
                   child_run=None, follow=False, poll_seconds=60, sleep_fn=time.sleep):
    run_child=child_run or (lambda args: subprocess.run([sys.executable,str(COORDINATOR),*args],cwd=ROOT).returncode)
    ran=[]
    while True:
        manifests=registered_manifests(docs=docs,tracked_fn=tracked_fn)
        pending=[row for row in manifests if not completed_checkpoint(row[2],formal_root=formal_root)]
        if pending:
            _sequence,path,data=pending[0]
            if tracked_fn is _tracked and not _tracked(path):
                raise RuntimeError("only tracked immutable COT manifests can be run")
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
    result=run_registered(follow=args.follow,poll_seconds=args.poll_seconds)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if result.get("exit_code",0)==0 else 2

if __name__=="__main__":raise SystemExit(main())
