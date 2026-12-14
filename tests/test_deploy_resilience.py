"""部署腳本的抗斷線行為：傳輸層重試、分塊續傳、暫存清理、FxExec 使用中＝警告。
全用假 runner（打樁 subprocess.run）：不連工作站、不綁任何埠。"""
import base64
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import deploy_edge  # noqa: E402
import deploy_windows_client as dwc  # noqa: E402
from fx.shadow.hosts import Host  # noqa: E402

TOKEN = "edge-token-0123456789abcd"
ST = {"bridge": {"symbol_map": {"EURUSD": "EURUSD"}}, "edge": {"root": ".edge"}}


@pytest.fixture
def host(tmp_path):
    return Host(id="windows-office", host="10.0.0.9", user="fxoffice", identity_file=tmp_path / "id",
                known_hosts_file=tmp_path / "kh", python=r"runtime\python.exe", remote_root=".fx-shadow-worker",
                remote_home="C:/Users/fxoffice", port=22)


def _sha(b):
    return hashlib.sha256(b).hexdigest()


class FakeWS:
    """有狀態的假工作站：scp 寫進 files；ssh 依腳本內容分類回應；可排程連線層失敗。"""

    def __init__(self):
        self.files = {}              # "<stage>/<name>" -> bytes
        self.scp = []                # (rel, ok)
        self.scripts = []
        self.removed = []
        self.markers = {}
        self.listing = []
        self.fail = []               # [matcher, remaining, rc, stderr]
        self.install_runs = 0
        self.build_out = "ab" * 32
        self.sleeps = []

    def fail_when(self, matcher, times, rc=255, stderr="Connection reset by peer"):
        self.fail.append([matcher, times, rc, stderr])

    def _failure(self, kind, key):
        for f in self.fail:
            if f[1] > 0 and f[0](kind, key):
                f[1] -= 1
                return subprocess.CompletedProcess([], f[2], "", f[3] + f" {TOKEN}")
        return None

    def __call__(self, argv, **kw):
        if argv[0].endswith("scp"):
            rel = argv[-1].split(":", 1)[1].split("/.fx-shadow-worker/", 1)[1]
            bad = self._failure("scp", rel)
            self.scp.append((rel, bad is None))
            if bad:
                return bad
            self.files[rel] = Path(argv[-2]).read_bytes()
            return subprocess.CompletedProcess(argv, 0, "", "")
        script = base64.b64decode(re.search(r"-EncodedCommand (\S+)$", argv[-1]).group(1)).decode("utf-16-le")
        self.scripts.append(script)
        bad = self._failure("ssh", script)
        if bad:
            return bad
        return subprocess.CompletedProcess(argv, 0, self._respond(script) + "\n", "")

    def _stage_of(self, script):
        m = re.search(r"'(\.(?:client-install|client-build)-[0-9a-f]{12})'", script)
        return m.group(1) if m else None

    def _respond(self, script):
        stage = self._stage_of(script)
        if "Get-ChildItem -LiteralPath $dir -File -Filter" in script:
            name = re.search(r"-Filter '([^']+)\.\*\.part'", script).group(1)
            o = {k.split("/", 1)[1]: _sha(v) for k, v in self.files.items()
                 if k.startswith(stage + "/") and k.endswith(".part") and k.split("/", 1)[1].startswith(name + ".")}
            if f"{stage}/{name}" in self.files:
                o["__final__"] = _sha(self.files[f"{stage}/{name}"])
            return json.dumps(o)
        if "chunk checksum mismatch" in script:
            name = re.search(r"\$target = Join-Path \$dir '([^']+)'", script).group(1)
            want = re.search(r"\$want = '([0-9a-f]{64})'", script).group(1)
            parts = re.findall(r"@\('([^']+\.part)','([0-9a-f]{64})'\)", script)
            if f"{stage}/{name}" not in self.files or _sha(self.files[f"{stage}/{name}"]) != want:
                data = b""
                for pn, ph in parts:
                    assert _sha(self.files[f"{stage}/{pn}"]) == ph
                    data += self.files[f"{stage}/{pn}"]
                assert _sha(data) == want
                self.files[f"{stage}/{name}"] = data
            for pn, _ in parts:
                self.files.pop(f"{stage}/{pn}", None)
            return ""
        if "install-result-" in script:
            marker = re.search(r"install-result-[0-9a-f]{16}\.json", script).group(0)
            if marker not in self.markers:
                self.install_runs += 1
                self.markers[marker] = json.dumps({"backend_updated": True, "sha256": "x"})
            return self.markers[marker]
        if "ConvertTo-Json -InputObject @($o)" in script:
            return json.dumps(self.listing)
        if "Remove-Item -LiteralPath $p -Recurse -Force" in script and stage:
            self.removed.append(stage)
            self.files = {k: v for k, v in self.files.items() if not k.startswith(stage + "/")}
            return ""
        if "FxExec build failed" in script:
            return self.build_out
        if "edge-entry-ok" in script:
            return "edge-entry-ok"
        if "$o[$p]=" in script:      # remote_hashes
            names = re.findall(r"'([^']+)'", script.split("@(", 1)[1].split(")", 1)[0])
            return json.dumps({n: (_sha(self.files[n]) if n in self.files else None) for n in names})
        return ""


@pytest.fixture
def ws(monkeypatch):
    w = FakeWS()
    monkeypatch.setattr(subprocess, "run", w)
    monkeypatch.setattr(dwc.time, "sleep", lambda s: w.sleeps.append(s))
    return w


# ── 1. 傳輸層重試 ───────────────────────────────────────────
def test_ssh_255_retried_until_success_with_backoff(host, ws):
    ws.fail_when(lambda k, key: k == "ssh", 3)
    assert dwc._remote_result(host, "Write-Output 1") == ""
    assert ws.sleeps == [5, 15, 30]
    assert len(ws.scripts) == 4


def test_retry_is_bounded_five_attempts(host, ws):
    ws.fail_when(lambda k, key: k == "ssh", 99)
    with pytest.raises(RuntimeError, match="返回碼 255"):
        dwc._remote_result(host, "Write-Output 1")
    assert len(ws.scripts) == 5 and ws.sleeps == [5, 15, 30, 60]


def test_non_idempotent_command_is_not_retried(host, ws):
    ws.fail_when(lambda k, key: k == "ssh", 1)
    with pytest.raises(RuntimeError):
        dwc._remote_result(host, "Write-Output 1", retry=False)
    assert len(ws.scripts) == 1 and ws.sleeps == []


def test_scp_connection_text_with_rc1_is_retried_but_denied_is_not(host, ws, tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    ws.fail_when(lambda k, key: k == "scp", 1, rc=1, stderr="client_loop: send disconnect: Broken pipe")
    dwc._upload_once(host, f, f"{host.remote_root}/.client-install-0123456789ab/a.bin")
    assert [ok for _, ok in ws.scp] == [False, True]
    ws.scp.clear(); ws.fail.clear()
    ws.fail_when(lambda k, key: k == "scp", 1, rc=1, stderr="Permission denied")
    with pytest.raises(RuntimeError, match="返回碼 1"):
        dwc._upload_once(host, f, f"{host.remote_root}/.client-install-0123456789ab/a.bin")
    assert len(ws.scp) == 1


def test_timeout_is_retried_then_raises(host, monkeypatch):
    calls = []
    monkeypatch.setattr(dwc.time, "sleep", lambda s: None)

    def boom(argv, **kw):
        calls.append(1)
        raise subprocess.TimeoutExpired(argv, 1)
    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(RuntimeError, match="逾時"):
        dwc.run_transport(["ssh"], timeout=1)
    assert len(calls) == 5


def test_retry_messages_never_contain_token_or_encoded_script(host, ws, capsys):
    ws.fail_when(lambda k, key: k == "ssh", 2)
    r = deploy_edge.remote_ps(host, "Write-Output 1", scrub=(TOKEN,))
    assert r.returncode == 0
    err = capsys.readouterr().err
    assert "[重試]" in err and TOKEN not in err and "EncodedCommand" not in err


# ── 2. 分塊續傳 ────────────────────────────────────────────
def _big(tmp_path, n=4):
    f = tmp_path / "package.zip"
    f.write_bytes(b"".join(bytes([i]) * dwc.CHUNK_SIZE for i in range(n)) + b"tail")   # n+1 塊
    return f


def test_resume_uploads_only_missing_or_mismatched_chunks(host, ws, tmp_path):
    f = _big(tmp_path)
    stage = ".client-install-0123456789ab"
    data = f.read_bytes()
    blocks = [data[i:i + dwc.CHUNK_SIZE] for i in range(0, len(data), dwc.CHUNK_SIZE)]
    assert len(blocks) == 5
    ws.files[f"{stage}/package.zip.00000.part"] = blocks[0]          # 已有且正確
    ws.files[f"{stage}/package.zip.00001.part"] = blocks[1]          # 已有且正確
    ws.files[f"{stage}/package.zip.00002.part"] = b"corrupt"         # 不符 ⟹ 重傳
    dwc._upload(host, f, stage)
    assert sorted(r.rsplit("/", 1)[1] for r, _ in ws.scp) == ["package.zip.00002.part", "package.zip.00003.part",
                                                              "package.zip.00004.part"]
    assert ws.files[f"{stage}/package.zip"] == data
    assert not [k for k in ws.files if k.endswith(".part")]


def test_failed_chunk_retransmits_only_that_chunk(host, ws, tmp_path):
    f = _big(tmp_path)
    stage = ".client-install-0123456789ab"
    ws.fail_when(lambda k, key: k == "scp" and key.endswith("00002.part"), 2)
    dwc._upload(host, f, stage)
    counts = {}
    for rel, _ in ws.scp:
        counts[rel.rsplit("/", 1)[1]] = counts.get(rel.rsplit("/", 1)[1], 0) + 1
    assert counts["package.zip.00002.part"] == 3
    assert all(v == 1 for k, v in counts.items() if not k.endswith("00002.part"))
    assert ws.files[f"{stage}/package.zip"] == f.read_bytes()


def test_chunk_failure_after_all_retries_aborts_without_merge(host, ws, tmp_path):
    f = _big(tmp_path)
    ws.fail_when(lambda k, key: k == "scp" and key.endswith("00001.part"), 99)
    with pytest.raises(RuntimeError, match="上傳 package.zip.00001.part 失敗"):
        dwc._upload(host, f, ".client-install-0123456789ab")
    assert not any("chunk checksum mismatch" in s for s in ws.scripts)


def test_complete_remote_file_skips_all_uploads(host, ws, tmp_path):
    f = _big(tmp_path)
    stage = ".client-install-0123456789ab"
    ws.files[f"{stage}/package.zip"] = f.read_bytes()
    dwc._upload(host, f, stage)
    assert ws.scp == [] and len(ws.scripts) == 1


def test_merge_script_is_idempotent_by_construction(host, ws, tmp_path):
    f = _big(tmp_path)
    dwc._upload(host, f, ".client-install-0123456789ab")
    merge = next(s for s in ws.scripts if "chunk checksum mismatch" in s)
    assert "Test-Path -LiteralPath $target -PathType Leaf" in merge and ".merge" in merge and "Move-Item" in merge


# ── 3. 穩定的安裝目錄名 ─────────────────────────────────────
def test_package_bytes_and_stage_name_are_stable(tmp_path, monkeypatch):
    a, b = tmp_path / "a.zip", tmp_path / "b.zip"
    dwc._package(a, install=True, backend_only=True)
    import time as _t
    real = _t.time
    monkeypatch.setattr(_t, "time", lambda: real() + 5000)
    dwc._package(b, install=True, backend_only=True)
    assert dwc._sha256(a) == dwc._sha256(b)
    assert dwc.install_stage_name(dwc._sha256(a)) == ".client-install-" + dwc._sha256(a)[:12]
    assert dwc.is_install_stage_name(dwc.install_stage_name(dwc._sha256(a)))


# ── 4. 清理：名稱嚴格匹配 ───────────────────────────────────
OLD = 3 * 86400
BAD_NAMES = ["..", "../x", "..\\x", ".", ".client-install-0123456789AB", ".client-install-0123456789ab\n",
             ".client-install-0123456789abc", ".client-install-0123456789a", "client-install-0123456789ab",
             " .client-install-0123456789ab", ".client-install-0123456789ab; calc", ".client-install-0123456789ab/..",
             ".client-install-*", ".client-build-0123456789ab", "x.client-install-0123456789ab", "", None, 5]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_install_stage_name_rejects_malicious(name):
    assert not dwc.is_install_stage_name(name)
    if name != ".client-build-0123456789ab":      # 建置暫存名本身合法（只是不是安裝暫存）
        with pytest.raises(ValueError):
            dwc._assert_stage_name(name)


def test_remove_stage_refuses_bad_name_without_any_remote_call(host, ws):
    for name in BAD_NAMES:
        if name == ".client-build-0123456789ab":
            continue
        with pytest.raises(ValueError):
            dwc._remove_stage(host, name)
    assert ws.scripts == []


def test_stale_selection_rules():
    keep = ".client-install-aaaaaaaaaaaa"
    listing = [{"name": ".client-install-bbbbbbbbbbbb", "age_s": OLD, "reparse": False},      # 刪
               {"name": ".client-install-cccccccccccc", "age_s": 86400, "reparse": False},   # 太新
               {"name": keep, "age_s": OLD, "reparse": False},                                # 當前
               {"name": ".client-install-dddddddddddd", "age_s": OLD, "reparse": True},       # junction
               {"name": ".client-install-eeeeeeeeeeee", "age_s": "999999", "reparse": False}, # 型別怪
               {"name": ".client-install-ffffffffffff", "age_s": True, "reparse": False}]
    listing += [{"name": n, "age_s": OLD, "reparse": False} for n in BAD_NAMES]
    listing += ["junk", None, {"age_s": OLD}]
    assert dwc.stale_install_stages(listing, keep) == [".client-install-bbbbbbbbbbbb"]
    assert dwc.stale_install_stages("nope", keep) == []


def test_cleanup_only_issues_remove_for_valid_old_non_current(host, ws):
    keep = ".client-install-aaaaaaaaaaaa"
    ws.listing = [{"name": ".client-install-bbbbbbbbbbbb", "age_s": OLD, "reparse": False},
                  {"name": keep, "age_s": OLD, "reparse": False}]
    ws.listing += [{"name": n, "age_s": OLD, "reparse": False} for n in BAD_NAMES]
    removed, warnings = dwc.cleanup_stale_stages(host, keep)
    assert removed == [".client-install-bbbbbbbbbbbb"] and warnings == []
    assert ws.removed == [".client-install-bbbbbbbbbbbb"]
    rm = [s for s in ws.scripts if "Remove-Item" in s]
    assert len(rm) == 1 and "Join-Path $root '.client-install-bbbbbbbbbbbb'" in rm[0]
    assert "refusing to remove a reparse point" in rm[0]


def test_cleanup_is_best_effort(host, ws):
    ws.listing = [{"name": ".client-install-bbbbbbbbbbbb", "age_s": OLD, "reparse": False}]
    ws.fail_when(lambda k, key: k == "ssh" and "Remove-Item" in key, 99, rc=1, stderr="busy")
    removed, warnings = dwc.cleanup_stale_stages(host, ".client-install-aaaaaaaaaaaa")
    assert removed == [] and len(warnings) == 1


# ── 5. install 端到端：續傳、清理、不重裝 ──────────────────────
@pytest.fixture
def installable(monkeypatch):
    monkeypatch.setattr(dwc, "probe", lambda h, timeout=None: {"ok": True})
    monkeypatch.setattr(dwc, "deps_sha256", lambda: {"combined": "d" * 64})


def test_install_success_removes_own_stage_and_cleans_old(host, ws, installable):
    ws.listing = [{"name": ".client-install-bbbbbbbbbbbb", "age_s": OLD, "reparse": False}]
    result = dwc.install(host, backend_only=True)
    assert result["backend_updated"] is True and ws.install_runs == 1
    own = [s for s in ws.removed if s != ".client-install-bbbbbbbbbbbb"]
    assert len(own) == 1 and dwc.is_install_stage_name(own[0])
    assert ".client-install-bbbbbbbbbbbb" in ws.removed


def test_install_resume_reuses_stage_and_skips_uploaded_and_finished_work(host, ws, installable):
    ws.fail_when(lambda k, key: k == "ssh" and "install-result-" in key, 1)     # 安裝指令那一下斷線
    with pytest.raises(RuntimeError):
        dwc.install(host, backend_only=True)
    assert ws.install_runs == 0 and not ws.removed                              # 不自動重試、保留暫存
    stages = {r.split("/")[0] for r, _ in ws.scp}
    assert len(stages) == 1
    first_scp = len(ws.scp)
    result = dwc.install(host, backend_only=True)                               # 重跑
    assert result["backend_updated"] is True
    assert {r.split("/")[0] for r, _ in ws.scp} == stages                       # 同一個目錄
    assert [r.rsplit("/", 1)[1] for r, _ in ws.scp[first_scp:]] == ["install.ps1"]   # 只重傳小腳本，塊不重傳
    assert ws.removed[0] in stages


def test_install_replays_marker_instead_of_reinstalling(host, ws, installable):
    dwc.install(host, backend_only=True)
    assert ws.install_runs == 1
    inv = next(s for s in ws.scripts if "install-result-" in s)
    assert inv.index("[IO.File]::ReadAllText($marker)") < inv.index("-WorkerRoot $root")   # 先看標記再執行


# ── 6. FxExec 使用中＝警告 ──────────────────────────────────
@pytest.fixture
def edge(host, ws, monkeypatch):
    monkeypatch.setattr(deploy_edge, "load_token", lambda bst, root: TOKEN)
    monkeypatch.setattr(deploy_edge, "_backend_update", lambda h: {"backend_updated": True, "sha256": "x"})
    monkeypatch.setattr(deploy_edge, "package_public_key", lambda: None)
    return ws


def test_fxexec_in_use_is_warning_not_failure_and_later_steps_run(host, edge):
    edge.build_out = deploy_edge.IN_USE_MARK
    out = []
    assert deploy_edge.cmd_push(host, ST, skip_backend=True, out=out.append) == 0
    text = "\n".join(out)
    assert "FxExec 面板執行中，新版待下次關閉面板時換上" in text and "[警告]" in text
    assert "[失敗]" not in text and "push 完成" in text
    assert any("edge-entry-ok" in s for s in edge.scripts)          # 後續冒煙照跑
    assert TOKEN not in text


def test_fxexec_build_script_only_swallows_io_errors(host, edge):
    deploy_edge.cmd_push(host, ST, skip_backend=True, out=lambda s: None)
    build = next(s for s in edge.scripts if "FxExec build failed" in s)
    assert "catch [System.IO.IOException],[System.UnauthorizedAccessException]" in build
    assert "FXEXEC_IN_USE" in build


def test_real_build_failure_still_fails_push(host, edge):
    edge.fail_when(lambda k, key: k == "ssh" and "FxExec build failed" in key, 1, rc=1, stderr="FxExec build failed")
    out = []
    assert deploy_edge.cmd_push(host, ST, skip_backend=True, out=out.append) == 1
    assert "遠端編譯 FxExec 失敗" in "\n".join(out)


def test_push_survives_transient_255_in_middle_steps(host, edge):
    edge.fail_when(lambda k, key: k == "ssh" and "edge-entry-ok" in key, 2)
    edge.fail_when(lambda k, key: k == "scp" and key.endswith("symbols.yaml"), 1)
    out = []
    assert deploy_edge.cmd_push(host, ST, skip_backend=True, out=out.append) == 0
    assert TOKEN not in "\n".join(out)
