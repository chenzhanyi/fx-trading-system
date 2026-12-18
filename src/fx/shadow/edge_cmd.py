"""`fx shadow edge seed|retire|status`：影子管道上工作站的切換指令（設計 §10.4–10.5）。

遠端動作全部經 Remote 介面（測試注入假的）；SshRemote 用既有的 SSH／SCP 釘選設定與固定的 PowerShell 模板，
只拼入已驗證的相對路徑（管道代號受 ID_RE 限制）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..edge import shadow_protocol as sp
from ..edge.outbox import iso
from . import edge_apply as ea, handoff
from ..edge import shadow_retirement as sr

EDGE_SHADOW = ".edge/shadow"
_REL_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,200}")


def _rel(value: str) -> str:
    if not _REL_RE.fullmatch(value) or ".." in value.split("/"):
        raise ValueError(f"不合法的遠端相對路徑：{value!r}")
    return value


def remote_dir(name: str) -> str:
    from .runner import ID_RE
    if not ID_RE.fullmatch(name or ""):
        raise ValueError("管道代號不合法")
    return f"{EDGE_SHADOW}/{name}"


# ── 遠端介面 ─────────────────────────────────────────────
class Remote:
    """相對工作站根（<remote_home>/<remote_root>）的檔案操作。"""

    def exists(self, rel: str) -> bool: raise NotImplementedError
    def read(self, rel: str) -> bytes | None: raise NotImplementedError
    def mkdir(self, rel: str): raise NotImplementedError
    def upload(self, local: Path, rel: str): raise NotImplementedError
    def sha256(self, rel: str) -> str | None: raise NotImplementedError
    def put_empty(self, rel: str): raise NotImplementedError
    def rename(self, rel: str, new_name: str): raise NotImplementedError
    def extract_zip(self, rel_zip: str, rel_dest: str): raise NotImplementedError


class SshRemote(Remote):
    # 手機熱點上行窄：scp 不限速會塞滿上行，SSH 保活 15 秒收不到回應就斷（連帶 edge-pull 也斷）。
    UPLOAD_LIMIT_KBIT = 600

    def __init__(self, host, remote_root: str | None = None, *, timeout: int = 120,
                 upload_limit_kbit: int | None = UPLOAD_LIMIT_KBIT):
        from .hosts import _remote_path
        self.upload_limit_kbit = upload_limit_kbit
        self.host = host
        self.root = _remote_path(remote_root or host.remote_root, "remote_root", allow_absolute=False)
        self.timeout = timeout

    def _ps(self, script: str, timeout: int | None = None) -> str:
        import base64
        script = ("$ProgressPreference='SilentlyContinue'; $ErrorActionPreference='Stop'; "
                  f"$root=(Join-Path {self.host.powershell_home} '{self.root.replace('/', chr(92))}'); " + script)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        argv = [*self.host._base_command(batch=True),
                "powershell -NoProfile -NonInteractive -EncodedCommand " + encoded]
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=timeout or self.timeout, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"遠端指令失敗（返回碼 {result.returncode}）："
                               f"{((result.stderr or '') + (result.stdout or '')).strip()[:500]}")
        return result.stdout.strip()

    @staticmethod
    def _path(rel: str) -> str:
        return "(Join-Path $root '" + _rel(rel).replace("/", "\\") + "')"

    def exists(self, rel):
        return self._ps(f"if(Test-Path -LiteralPath {self._path(rel)}){{'yes'}}else{{'no'}}").endswith("yes")

    def read(self, rel):
        out = self._ps(f"$p={self._path(rel)}; if(Test-Path -LiteralPath $p -PathType Leaf)"
                       "{[Convert]::ToBase64String([IO.File]::ReadAllBytes($p))}else{'-'}")
        last = out.splitlines()[-1].strip() if out else "-"
        if last == "-":
            return None
        import base64
        return base64.b64decode(last, validate=True)

    def mkdir(self, rel):
        self._ps(f"New-Item -ItemType Directory -Force -Path {self._path(rel)} | Out-Null")

    def upload(self, local, rel):
        argv = self.host.upload_command(local, f"{self.root}/{_rel(rel)}")
        if self.upload_limit_kbit:
            argv = [argv[0], "-l", str(int(self.upload_limit_kbit)), *argv[1:]]
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=max(self.timeout, 600), check=False)
        if result.returncode != 0:
            raise RuntimeError(f"上傳 {rel} 失敗：{(result.stderr or '').strip()[:300]}")

    def sha256(self, rel):
        out = self._ps(f"$p={self._path(rel)}; if(Test-Path -LiteralPath $p -PathType Leaf)"
                       "{(Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLowerInvariant()}else{'-'}")
        last = out.splitlines()[-1].strip() if out else "-"
        return None if last == "-" else last

    def put_empty(self, rel):
        self._ps(f"[IO.File]::WriteAllBytes({self._path(rel)}, [byte[]]@())")

    def rename(self, rel, new_name):
        if "/" in new_name or "\\" in new_name:
            raise ValueError("new_name 只能是名稱")
        self._ps(f"Rename-Item -LiteralPath {self._path(rel)} -NewName '{_rel(new_name)}'")

    def extract_zip(self, rel_zip, rel_dest):
        self._ps(f"$z={self._path(rel_zip)}; Expand-Archive -LiteralPath $z -DestinationPath {self._path(rel_dest)} "
                 "-Force; Remove-Item -LiteralPath $z", timeout=max(self.timeout, 600))


def ssh_remote(settings: dict, host_id: str) -> Remote:
    from .hosts import load_hosts
    host = load_hosts(settings).get(host_id)
    if host is None or not host.enabled:
        raise ValueError(f"沒有啟用的工作站 {host_id}（settings 的 shadow.workers）")
    pull = ((settings.get("edge") or {}).get("pull") or {})
    remote_root = ((pull.get("hosts") or {}).get(host_id) or {}).get("remote_root") or host.remote_root
    return SshRemote(host, remote_root)


EDGE_MASTER = ".edge/master"


def seed_master(remote: Remote, *, master_root: Path | None = None, policy_path: Path | None = None,
                out=print) -> list[str]:
    """工作站還沒有某品種的主 K 線庫 ⟹ 從 Mac 帶一份過去（每品種一次）。

    主 K 線在讀者裡只補落後 4 天內的分鐘；工作站的庫若從空開始，離 start_utc 太遠就永遠不補，
    主 K 線服務中的品種（EURUSD）管道會一直等。帶過去之後由工作站本機行情接著建。
    複製時拿該品種的主 K 線鎖，確保快照一致；.lock 檔不帶。"""
    import zipfile
    from ..master.policy import apply_live_collection, load_policy, master_dir
    from ..master.store import MasterStore
    try:
        policy = load_policy(policy_path)
    except FileNotFoundError:
        return []
    if policy_path is None and not os.environ.get("FX_MASTER_POLICY"):
        policy = apply_live_collection(policy)
    if not policy.get("build_in_readers") and not any((policy.get("serve") or {}).values()):
        return []
    root = Path(master_root) if master_root is not None else master_dir(None)
    store = MasterStore(root)
    sent = []
    for symbol in policy.get("symbols") or ():
        if remote.exists(f"{EDGE_MASTER}/{symbol}/status.json"):
            continue
        src = store.sym_dir(symbol)
        if not (src / "status.json").is_file():
            out(f"[警告] Mac 沒有 {symbol} 的主 K 線庫，工作站將從空開始")
            continue
        with tempfile.TemporaryDirectory(prefix="fx-edge-master-") as work:
            archive = Path(work) / f"_seed-{symbol}.zip"
            with store.lock(symbol), zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                for path in sorted(src.rglob("*")):
                    if path.is_file() and path.name != ".lock" and not path.name.endswith(".tmp"):
                        zf.write(path, Path(symbol) / path.relative_to(src))
            rel = f"{EDGE_MASTER}/_seed-{symbol}.zip"
            remote.mkdir(EDGE_MASTER)
            remote.upload(archive, rel)
            if remote.sha256(rel) != _sha256_file(archive):
                raise RuntimeError(f"工作站上的 {symbol} 主 K 線封包 sha256 不同")
            remote.extract_zip(rel, EDGE_MASTER)
        if not remote.exists(f"{EDGE_MASTER}/{symbol}/status.json"):
            raise RuntimeError(f"{symbol} 主 K 線解開後找不到 status.json")
        out(f"已把 {symbol} 主 K 線庫帶到工作站")
        sent.append(symbol)
    return sent


# ── seed ─────────────────────────────────────────────────
def seed(root, data_dir, name, host_id, phase, remote: Remote, *, force=False, lock_timeout=300.0,
         out=print, seed_master_fn=None) -> dict:
    """Mac 帳本做一致快照 → 上傳（ledger → published.json → 最後 .ready）→ 登記。"""
    from .runner import ID_RE, journal_for
    if phase not in ("parallel", "edge"):
        raise ValueError("phase 必須是 parallel 或 edge")
    if not ID_RE.fullmatch(host_id or ""):
        raise ValueError("工作站代號不合法")
    root, data_dir = Path(root), Path(data_dir)
    journal = journal_for(root, name)
    if not journal.path.is_file():
        raise ValueError(f"找不到影子管道 {name}")
    rdir = remote_dir(name)
    with handoff.locked(root, name):
        previous = handoff.read(root, name)
        if previous and previous["step"] not in handoff.TERMINAL:
            if (previous["kind"] != "seed" or previous["entry"]["host"] != host_id
                    or previous["entry"]["phase"] != phase):
                raise ValueError("管道有未完交接，請先核對原工作站")
            if previous["step"] == "arming":
                if not handoff.verify_seed(remote, rdir, previous):
                    raise ValueError("就緒回覆未確認，保留原交接記錄，暫停推進")
                handoff.set_registration(root, previous, previous["entry"])
                handoff.save(root, previous, step="seeded")
                return {"name": name, **previous["entry"], "published": previous["published"]}
            # Nothing in the pre-arming states ever sends .ready. Verify absence
            # and isolate our staging area before releasing the local writer.
            _abort_staging(root, remote, rdir, previous)
            raise ValueError("上次交接已確認未啟動，已保留暫存證據，可重新登記")
        entry = ea.read_registry(root).get(name)
        if entry:
            raise ValueError(f"{name} 已登記（{entry['host']}／{entry['phase']}）；先 retire 再 seed")
        if remote.exists(rdir):
            raise ValueError(f"工作站已有就緒或尚待核對的目錄 {rdir}，請先核對及封存")
        entry = {"host": host_id, "phase": phase, "since": iso(time.time())}
        op = handoff.start(root, name, "seed", entry, "prepared")
        with tempfile.TemporaryDirectory(prefix="fx-edge-seed-") as work:
            snap = Path(work) / "ledger.sqlite3"
            try:
                if phase == "edge":
                    handoff.set_registration(root, op, {**entry, "phase": "handover"})
                with ea.tick_lock(root, name, blocking=True, timeout=lock_timeout) as held:
                    if not held:
                        raise TimeoutError(f"{lock_timeout:.0f} 秒內拿不到 {name} 的推進鎖")
                    ea.snapshot_ledger(journal.path, snap)
                published = ea.published_for(snap)
                if phase == "parallel":
                    target = ea.parallel_dir(data_dir, host_id, name)
                    ea.snapshot_ledger(snap, target / "ledger.sqlite3")
                local_sha = _sha256_file(snap)
                pub_bytes = ea.dump_published(published)
                pub_file = Path(work) / "published.json"
                pub_file.write_bytes(pub_bytes)
                op = handoff.save(root, op, step="uploading", snapshot_sha256=local_sha, published=published)
                if seed_master_fn is not None:
                    seed_master_fn(remote, out=out)
                stage = f"{EDGE_SHADOW}/staging-{op['id']}"
                remote.mkdir(stage)
                import zipfile
                packed = Path(work) / "_ledger.zip"
                with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as zf:
                    zf.write(snap, "ledger.sqlite3")
                    zf.writestr(sr.SEED_ID, op["id"])
                remote.upload(packed, f"{stage}/_ledger.zip")
                remote.extract_zip(f"{stage}/_ledger.zip", stage)
                if (remote.sha256(f"{stage}/ledger.sqlite3") != local_sha
                        or remote.read(f"{stage}/{sr.SEED_ID}") != op["id"].encode()):
                    raise RuntimeError("工作站上的帳本或交接編號與快照不同")
                remote.upload(pub_file, f"{stage}/published.json")
                if remote.sha256(f"{stage}/published.json") != _sha256_bytes(pub_bytes):
                    raise RuntimeError("工作站上的 published.json sha256 不同")
                remote.rename(stage, name)
                ea.clear_alarm(data_dir / host_id, name)
                handoff.set_registration(root, op, entry)
                op = handoff.save(root, op, step="arming")
                remote.put_empty(f"{rdir}/.ready")
                handoff.save(root, op, step="seeded")
            except BaseException:
                if op["step"] != "arming":
                    _abort_staging(root, remote, rdir, op)
                raise
    out(f"{name} 已 seed 到 {host_id}（{phase}），起點 {json.dumps(published['base'], ensure_ascii=False)}")
    return {"name": name, **entry, "published": published}


def _abort_staging(root, remote, rdir, op):
    if remote.exists(rdir):
        if (remote.exists(f"{rdir}/.ready") or
                remote.read(f"{rdir}/{sr.SEED_ID}") != op["id"].encode()):
            raise ValueError("工作站暫存目錄來源未能確認，保留交接記錄，暫停推進")
        remote.rename(rdir, f"aborted-{op['id']}-{op['pipeline']}")
    stage = f"{EDGE_SHADOW}/staging-{op['id']}"
    if remote.exists(stage):
        if remote.exists(f"{stage}/.ready"):
            raise ValueError("暫存目錄內有未知的就緒帳本，保留交接記錄")
        remote.rename(stage, f"aborted-stage-{op['id']}")
    handoff.set_registration(root, op, None)
    handoff.save(root, op, step="aborted")


def _sha256_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── retire ───────────────────────────────────────────────
def retire(root, data_dir, name, remote: Remote, *, timeout=600.0, poll=5.0, force=False,
           sleep=time.sleep, clock=time.monotonic, out=print) -> dict:
    """工作站停用 → 等最後的記錄併完 → 刪登記（edge 即交還 Mac 推進）→ 遠端目錄改名。"""
    root, data_dir = Path(root), Path(data_dir)
    rdir = remote_dir(name)
    with handoff.locked(root, name):
        op = handoff.read(root, name)
        entry = ea.read_registry(root).get(name)
        if not op or op["step"] in handoff.TERMINAL:
            if entry is None:
                raise ValueError(f"{name} 沒有登記")
            if entry["phase"] == "handover":
                raise ValueError("交接尚未確認，請先核對原 seed")
            op = handoff.start(root, name, "retire", entry, "stopping")
        elif op["kind"] != "retire" or (entry is not None and entry != op["entry"]):
            raise ValueError("另一次交接尚未確認，保留登記")
        entry = op["entry"]
        target = ea.target_dir(root, data_dir, name, entry)
        moved = f"retired-{op['id']}.{name}"
        archive = f"{EDGE_SHADOW}/{moved}"
        if op["step"] == "stopping":
            if not remote.exists(rdir):
                raise ValueError("找不到原站帳本，保留登記與資源")
            # The disabled marker contains this operation's challenge. Partial
            # uploads disable immediately but cannot produce a matching receipt.
            current = remote.read(f"{rdir}/disabled")
            if current != op["id"].encode():
                if current and sr.OP_ID.fullmatch(current.decode("ascii", "replace")):
                    raise ValueError("原站停用記錄屬於另一次交接，保留登記")
                with tempfile.TemporaryDirectory(prefix="fx-retire-") as tmp:
                    marker = Path(tmp) / "disabled"
                    marker.write_bytes(op["id"].encode())
                    remote.upload(marker, f"{rdir}/disabled")
            deadline = clock() + timeout
            while True:
                receipt = handoff.retire_receipt(remote, rdir, op, data_dir / entry["host"], target / "ledger.sqlite3")
                if receipt:
                    break
                if clock() >= deadline:
                    raise TimeoutError(f"{timeout:.0f} 秒內未驗完停推、尾筆與併帳，保留登記與資源")
                sleep(poll)
            op = handoff.save(root, op, step="archiving", receipt=receipt, archive=moved)
        # Archive before deregistration. After a lost rename reply, re-read
        # the same operation's receipt in its one possible location.
        if remote.exists(rdir):
            if remote.exists(archive):
                raise ValueError("原目錄與封存目錄同時存在，請核對")
            live = handoff.retire_receipt(remote, rdir, op, data_dir / entry["host"], target / "ledger.sqlite3")
            if live != op["receipt"]:
                raise ValueError("退役尾筆已變更，保留登記")
            remote.rename(rdir, moved)
        if (not remote.exists(archive) or handoff.retire_receipt(
                remote, archive, op, data_dir / entry["host"], target / "ledger.sqlite3") != op["receipt"]):
            raise ValueError("尚未核實原站封存，保留登記")
        handoff.set_registration(root, op, None)
        handoff.save(root, op, step="retired")
    base = op["receipt"]["proof"]["base"]
    out(f"{name} 已完成尾筆與序號核對，從 {entry['host']} 退回（{entry['phase']}）")
    return {"name": name, "entry": entry, "caught_up": True, "published_base": base,
            "applied": base, "receipt": op["receipt"], "remote_renamed": moved}

# ── status ───────────────────────────────────────────────
def _bar_fields(row: str) -> dict:
    """欄位 → 規範 JSON 文字（NaN 也能比；不比 recv_time）。"""
    data = json.loads(row)
    data.pop("recv_time", None)
    return {key: json.dumps(value, sort_keys=True) for key, value in data.items()}


def compare_ledgers(mac: Path, edge: Path) -> dict:
    """parallel 比對：共同時間範圍內 K 線逐根比（不比 recv_time），帳務行逐行比；回報第一個差異。"""
    from contextlib import ExitStack
    with ExitStack() as stack:
        a = stack.enter_context(sp.connect_ro(mac))
        b = stack.enter_context(sp.connect_ro(edge))
        a.execute("BEGIN")
        b.execute("BEGIN")
        ra = a.execute("SELECT MIN(time), MAX(time), COUNT(*) FROM bars").fetchone()
        rb = b.execute("SELECT MIN(time), MAX(time), COUNT(*) FROM bars").fetchone()
        bars = {"mac": {"count": ra[2]}, "edge": {"count": rb[2]}, "compared": 0, "first_diff": None}
        if ra[2] and rb[2]:
            lo, hi = max(ra[0], rb[0]), min(ra[1], rb[1])
            bars["common_from"] = _iso_ns(lo)
            bars["common_to"] = _iso_ns(hi)
            if lo <= hi:
                query = "SELECT time, row FROM bars WHERE time BETWEEN ? AND ? ORDER BY time"
                ia, ib = a.execute(query, (lo, hi)), b.execute(query, (lo, hi))
                while bars["first_diff"] is None:
                    x, y = next(ia, None), next(ib, None)
                    if x is None and y is None:
                        break
                    if x is None or y is None or x[0] != y[0]:
                        t = min(v[0] for v in (x, y) if v is not None)
                        bars["first_diff"] = {"time": _iso_ns(t), "field": "time",
                                              "mac": None if x is None or x[0] != t else "有",
                                              "edge": None if y is None or y[0] != t else "有"}
                        break
                    fa, fb = _bar_fields(x[1]), _bar_fields(y[1])
                    if fa != fb:
                        key = next(k for k in sorted(set(fa) | set(fb)) if fa.get(k) != fb.get(k))
                        bars["first_diff"] = {"time": _iso_ns(x[0]), "field": key,
                                              "mac": _loads(fa.get(key)), "edge": _loads(fb.get(key))}
                        break
                    bars["compared"] += 1
        ledger = {"first_diff": None}
        for kind in sp.LEDGER_KINDS:
            query = "SELECT seq, row FROM ledger WHERE kind = ? ORDER BY seq"
            rows_a = a.execute(query, (kind,)).fetchall()
            rows_b = b.execute(query, (kind,)).fetchall()
            ledger[kind] = {"mac": len(rows_a), "edge": len(rows_b)}
            if ledger["first_diff"] is None:
                for x, y in zip(rows_a, rows_b):
                    if x != y:
                        ledger["first_diff"] = {"kind": kind, "seq": x[0], "mac": x[1], "edge": y[1]}
                        break
    equal = bars["first_diff"] is None and ledger["first_diff"] is None
    return {"equal": equal, "bars": bars, "ledger": ledger}


def _loads(text):
    return None if text is None else json.loads(text)


def _iso_ns(value) -> str:
    import pandas as pd
    return pd.Timestamp(int(value), unit="ns", tz="UTC").isoformat()


def status(root, data_dir, name=None) -> dict:
    root, data_dir = Path(root), Path(data_dir)
    registry = ea.read_registry(root)
    out = {}
    for pipeline, entry in sorted(registry.items()):
        if name and pipeline != name:
            continue
        host_dir = data_dir / entry["host"]
        cursor = ea.read_json(host_dir / ea.CURSOR_FILE)
        pull = ea.read_json(host_dir / "pull_status.json")
        item = {**entry, "cursor_seq": cursor.get("seq", 0), "cursor_updated_at": cursor.get("updated_at"),
                "pending_groups": cursor.get("pending_groups", []),
                "mirror_last_seq": ea.MirrorReader(host_dir / "outbox").last_seq(),
                "remote_last_seq": pull.get("remote_last_seq"),
                "alarm": ea.active_alarm(ea.read_alarms(host_dir), pipeline, entry)}
        target = ea.target_dir(root, data_dir, pipeline, entry)
        if target is not None and (target / "ledger.sqlite3").is_file():
            with sp.connect_ro(target / "ledger.sqlite3") as db:
                db.execute("BEGIN")
                item["applied"] = sp.counts(db)
                item["as_of"] = json.loads(sp.status_text(db)).get("as_of")
            item["target"] = str(target)
        if entry["phase"] == "parallel" and target is not None and (target / "ledger.sqlite3").is_file() \
                and (root / pipeline / "ledger.sqlite3").is_file():
            item["compare"] = compare_ledgers(root / pipeline / "ledger.sqlite3", target / "ledger.sqlite3")
        out[pipeline] = item
    return out


# ── CLI ──────────────────────────────────────────────────
def add_args(parser):
    sub = parser.add_subparsers(dest="edge_action", required=True)
    s = sub.add_parser("seed", help="Mac 帳本做一致快照，上傳到工作站並登記")
    s.add_argument("name", metavar="管道代號")
    s.add_argument("--host", required=True, help="工作站代號（shadow.workers）")
    s.add_argument("--phase", choices=("parallel", "edge"), default="parallel")
    s.add_argument("--force", action="store_true", help="相容舊命令；現有帳本須先核對及封存")
    s.add_argument("--lock-timeout", type=float, default=300.0, help="edge：等 Mac 本輪推進結束的秒數")
    r = sub.add_parser("retire", help="工作站停用該管道，併完最後記錄後交還 Mac")
    r.add_argument("name", metavar="管道代號")
    r.add_argument("--timeout", type=float, default=600.0, help="等工作站已發佈與 Mac 已併入一致的秒數")
    r.add_argument("--force", action="store_true", help="相容舊命令；未取得完整退役回執時保留登記")
    t = sub.add_parser("status", help="兩邊進度、告警與 parallel 比對")
    t.add_argument("name", nargs="?", metavar="管道代號")


def command(args, root, settings, *, remote_factory=None):
    data_dir = ea.edge_data_dir(settings)
    production = remote_factory is None      # 注入假遠端（測試）時不碰真主 K 線庫
    remote_factory = remote_factory or (lambda host_id: ssh_remote(settings, host_id))
    if args.edge_action == "seed":
        from ..master.policy import master_dir
        mroot = master_dir(settings)
        seed(root, data_dir, args.name, args.host, args.phase, remote_factory(args.host), force=args.force,
             lock_timeout=args.lock_timeout,
             seed_master_fn=(lambda remote, out=print: seed_master(remote, master_root=mroot, out=out))
             if production else None)
    elif args.edge_action == "retire":
        entry = ea.read_registry(root).get(args.name)
        if entry is None:
            op = handoff.read(root, args.name)
            if not op or op["kind"] != "retire" or op["step"] != "archiving":
                raise ValueError(f"{args.name} 沒有登記")
            entry = op["entry"]
        retire(root, data_dir, args.name, remote_factory(entry["host"]), timeout=args.timeout, force=args.force)
    else:
        print(json.dumps(status(root, data_dir, args.name), ensure_ascii=False, indent=2))
        return
    sys.stdout.flush()
