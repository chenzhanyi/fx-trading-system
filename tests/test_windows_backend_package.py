import hashlib
import base64
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import deploy_windows_client as deploy


def test_backend_update_package_carries_reviewed_cot_runtime_and_no_data(tmp_path):
    bundle = tmp_path / "backend.zip"
    deploy._package(bundle, install=True, backend_only=True)

    with zipfile.ZipFile(bundle) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read("backend-manifest.json"))

        required = {
            "src/fx/shadow/worker.py",
            "src/fx/shadow/runner.py",
            "src/fx/strategies/loader.py",
            "src/fx/data/cot.py",
            "src/fx/data/cot_context.py",
            "src/fx/data/cot_live.py",
            "src/fx/data/cot_extension.py",
            "src/fx/data/cot_prefix.py",
            "src/fx/data/cot_index.py",
            "src/fx/inbox/cot_eligibility.py",
            "src/fx/inbox/ingest.py",
            "src/fx/genflow/state.py",
            "src/fx/stratgen/freeze.py",
            "config/cot/eligibility-registry.json",
            "config/cot/eligibility-history/"
            "4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285.json",
            "config/cot/eligibility-history/"
            "9c6af5d82c5c5f4b8ffea27e705ee9bcc5c2ff0552372c79b851e07077cfeed7.json",
        }
        assert required <= names
        assert not any(name.startswith(("data/", "cache/")) for name in names)
        assert "config/settings.yaml" not in names
        assert not any(name.lower().endswith((".parquet", ".csv", ".zip")) for name in names)

        for row in manifest["sources"] + manifest["eligibility_artifacts"]:
            raw = archive.read(row["path"])
            assert hashlib.sha256(raw).hexdigest() == row["sha256"]

        assert manifest["schema"] == "fx-windows-cot-backend-package-v1"
        assert "market data" in manifest["excluded"]
        assert manifest["prerequisites"] == {
            "worker_cot_root": "cache/cot",
            "second_round_extension_manifest_sha256":
            "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2",
        }


def test_backend_readiness_uses_pinned_import_and_cache_checks_without_status():
    script = deploy._install_script("a" * 64, "b" * 64,
                                    owner_shortcuts=False, backend_only=True)
    start = script.index("if ($backendOnly) {", script.index("Push-Location"))
    else_at = script.index("} else {", start)
    backend_branch = script[start:else_at]
    execute_at = script.index("if ($backendOnly) {", else_at)
    execute_else = script.index("} else {", execute_at)
    execute_branch = script[execute_at:execute_else]
    assert "CotStore.from_current" not in backend_branch
    assert "CotStore.from_manifest_sha" in deploy._backend_readiness_code()
    assert "Client status check failed" not in backend_branch
    assert "fx.workstation --root $WorkerRoot status" in script  # retained for interactive install

    encoded = next(line for line in backend_branch.splitlines() if "$smokeCode =" in line)
    payload = encoded.split("FromBase64String('", 1)[1].split("')", 1)[0]
    code = base64.b64decode(payload).decode("utf-8")
    assert "eligibility.load_manifest(expected_sha256=sha)" in code
    assert "CotStore.from_manifest_sha(root, sha)" in code
    assert "CotStore.from_manifest_sha(root, REVIEWED_SHADOW_COT_EXTENSION_SHA256)" in code
    assert "peek_live_cot_head_sha256" in code
    assert "deps_sha256()" in code
    assert "$smokePath = Join-Path $stage 'backend-readiness.py'" in backend_branch
    assert "[IO.File]::WriteAllText($smokePath, $smokeCode" in backend_branch
    assert "$readinessRaw = & $python -B $smokePath 2>&1 | Out-String" in execute_branch
    assert "ConvertFrom-Json" in execute_branch and "Backend COT readiness check failed (exit" in execute_branch
    assert "$python -B -c $smokeCode" not in execute_branch


def test_backend_post_probe_is_informational_when_status_lock_is_busy(monkeypatch):
    def locked_probe(*args, **kwargs):
        raise RuntimeError("worker status lock busy")

    monkeypatch.setattr(deploy, "probe", locked_probe)
    result = deploy._informational_probe(object())
    assert result["ok"] is False
    assert result["informational"] is True
    assert "status lock busy" in result["error"]


def test_backend_package_ships_engine_dep_files():
    """只更新後端也要帶上引擎本體（DEP_FILES）；否則工作站指紋停在舊版，永遠「待更新」。"""
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("dwc", root / "scripts" / "deploy_windows_client.py")
    dwc = importlib.util.module_from_spec(spec); spec.loader.exec_module(dwc)
    from fx.stratgen.freeze import DEP_FILES
    shipped = {p.relative_to(root).as_posix() for p in dwc._backend_sources()}
    assert set(DEP_FILES) <= shipped
