"""`fx shadow edge seed|retire|status`：影子管道上工作站的切換指令（設計 §10.4–10.5）。

遠端動作全部經 Remote 介面（測試注入假的）；SshRemote 用既有的 SSH／SCP 釘選設定與固定的 PowerShell 模板，
只拼入已驗證的相對路徑（管道代號受 ID_RE 限制）。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from ..edge import shadow_protocol as sp
from . import edge_apply as ea

EDGE_SHADOW = ".edge/shadow"
_REL_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,200}")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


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
    UPLOAD_LIMIT_KBIT = 1200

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
    from ..master.policy import load_policy, master_dir
    from ..master.store import MasterStore
    try:
        policy = load_policy(policy_path)
    except FileNotFoundError:
        return []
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
    registry = ea.read_registry(root)
    if name in registry:
        raise ValueError(f"{name} 已登記（{registry[name]['host']}／{registry[name]['phase']}）；先 retire 再 seed")
    rdir = remote_dir(name)
    if remote.exists(f"{rdir}/.ready"):
        if not force:
            raise ValueError(f"工作站上 {rdir} 已有就緒的帳本，拒絕覆蓋（確定要換掉加 --force）")
        remote.put_empty(f"{rdir}/disabled")
        moved = f"replaced-{_stamp()}-{name}"
        remote.rename(rdir, moved)
        out(f"工作站上舊的 {rdir} 已停用並改名為 {moved}")
    since = ea.now_iso()
    entry = {"host": host_id, "phase": phase, "since": since}
    registered = False
    host_dir = data_dir / host_id

    def register(phase_now):
        nonlocal registered
        ea.update_registry(root, lambda reg: {**reg, name: {**entry, "phase": phase_now}})
        registered = True

    with tempfile.TemporaryDirectory(prefix="fx-edge-seed-") as work:
        snap = Path(work) / "ledger.sqlite3"
        try:
            if phase == "edge":
                register("handover")             # Mac 主循環下一輪起不再推進這條管道
                with ea.tick_lock(root, name, blocking=True, timeout=lock_timeout) as held:
                    if not held:
                        raise TimeoutError(f"{lock_timeout:.0f} 秒內拿不到 {name} 的推進鎖（Mac 正在推進？）")
                    ea.snapshot_ledger(journal.path, snap)
            else:
                ea.snapshot_ledger(journal.path, snap)
            published = ea.published_for(snap)
            if phase == "parallel":
                target = ea.parallel_dir(data_dir, host_id, name)
                ea.snapshot_ledger(snap, target / "ledger.sqlite3")
            local_sha = _sha256_file(snap)
            pub_bytes = ea.dump_published(published)
            pub_file = Path(work) / "published.json"
            pub_file.write_bytes(pub_bytes)
            if seed_master_fn is not None:
                seed_master_fn(remote, out=out)
            remote.mkdir(rdir)
            # 帳本是 JSON 文字，壓縮後約剩 1/14：先壓再傳、遠端解開，再核對解開後的 sha256
            import zipfile
            packed = Path(work) / "_ledger.zip"
            with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(snap, "ledger.sqlite3")
            remote.upload(packed, f"{rdir}/_ledger.zip")
            remote.extract_zip(f"{rdir}/_ledger.zip", rdir)
            if remote.sha256(f"{rdir}/ledger.sqlite3") != local_sha:
                raise RuntimeError("工作站上的帳本 sha256 與快照不同")
            remote.upload(pub_file, f"{rdir}/published.json")
            if remote.sha256(f"{rdir}/published.json") != _sha256_bytes(pub_bytes):
                raise RuntimeError("工作站上的 published.json sha256 不同")
            ea.clear_alarm(host_dir, name)
            # 先登記、再放 .ready：工作站一就緒就可能開始發記錄，登記必須已在（parallel 未登記的記錄會被略過）。
            register(phase)
            remote.put_empty(f"{rdir}/.ready")
        except BaseException:
            if registered:
                try:
                    ea.update_registry(root, lambda reg: {k: v for k, v in reg.items() if k != name})
                except Exception as exc:  # noqa: BLE001
                    out(f"[警告] 回退登記失敗：{exc}；請手動檢查 {ea.registry_path(root)}")
            raise
    out(f"{name} 已 seed 到 {host_id}（{phase}），起點 {json.dumps(published['base'], ensure_ascii=False)}")
    return {"name": name, "host": host_id, "phase": phase, "since": since, "published": published}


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


def _counts(path: Path) -> dict | None:
    if not Path(path).is_file():
        return None
    with sp.connect_ro(path) as db:
        return sp.counts(db)


# ── retire ───────────────────────────────────────────────
def retire(root, data_dir, name, remote: Remote, *, timeout=600.0, poll=5.0, force=False,
           sleep=time.sleep, clock=time.monotonic, out=print) -> dict:
    """工作站停用 → 等最後的記錄併完 → 刪登記（edge 即交還 Mac 推進）→ 遠端目錄改名。"""
    root, data_dir = Path(root), Path(data_dir)
    registry = ea.read_registry(root)
    entry = registry.get(name)
    if entry is None:
        raise ValueError(f"{name} 沒有登記")
    rdir = remote_dir(name)
    present = remote.exists(rdir)
    if present:
        remote.put_empty(f"{rdir}/disabled")
    caught_up, pub_base, have = None, None, None
    target = ea.target_dir(root, data_dir, name, entry)
    if present and target is not None:
        deadline = clock() + timeout
        while True:
            raw = remote.read(f"{rdir}/published.json")
            try:
                pub_base = json.loads(raw.decode("utf-8"))["base"] if raw else None
            except (ValueError, KeyError, TypeError):
                pub_base = None
            have = _counts(target / "ledger.sqlite3")
            caught_up = pub_base is not None and pub_base == have
            if caught_up:
                break
            if clock() >= deadline:
                if not force:
                    raise TimeoutError(f"{timeout:.0f} 秒內工作站已發佈 {pub_base} 與 Mac 已併入 {have} 仍不一致；"
                                       "登記未動（確定要放棄未併入的部分加 --force）")
                out(f"[警告] 未等到一致就交還：工作站已發佈 {pub_base}，Mac 已併入 {have}")
                break
            sleep(poll)
    ea.update_registry(root, lambda reg: {k: v for k, v in reg.items() if k != name})
    moved = None
    if present:
        moved = f"retired-{_stamp()}-{name}"
        remote.rename(rdir, moved)
    out(f"{name} 已從 {entry['host']} 退回（{entry['phase']}）"
        + ("；Mac 接回推進" if entry["phase"] in ("edge", "handover") else ""))
    return {"name": name, "entry": entry, "caught_up": caught_up, "published_base": pub_base,
            "applied": have, "remote_renamed": moved}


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
    s.add_argument("--force", action="store_true", help="工作站上已有就緒帳本時停用並改名後覆蓋")
    s.add_argument("--lock-timeout", type=float, default=300.0, help="edge：等 Mac 本輪推進結束的秒數")
    r = sub.add_parser("retire", help="工作站停用該管道，併完最後記錄後交還 Mac")
    r.add_argument("name", metavar="管道代號")
    r.add_argument("--timeout", type=float, default=600.0, help="等工作站已發佈與 Mac 已併入一致的秒數")
    r.add_argument("--force", action="store_true", help="等不到一致也照樣刪登記（放棄未併入的部分）")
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
            raise ValueError(f"{args.name} 沒有登記")
        retire(root, data_dir, args.name, remote_factory(entry["host"]), timeout=args.timeout, force=args.force)
    else:
        print(json.dumps(status(root, data_dir, args.name), ensure_ascii=False, indent=2))
        return
    sys.stdout.flush()
