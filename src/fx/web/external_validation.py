"""Run a reviewed external rule through the local engine or the fx-next compatible backend.

mode="local" always uses fx.backtest.run_backtest; mode="fx-next" uses the separate
fx.external.fx_next_fill.run_fx_next_backtest (core engine files are untouched).
mode="fx-next-engine" runs the upstream fx-next engine itself in its own venv subprocess
(fx.external.fx_next_backend); its records carry backend="fx-next-engine" and are shown
in a separate block, never mixed with local results, screening or shadow.

Only the fixed translator's reviewed profile is accepted. Uploaded Python is never
loaded or executed; the translator emits its own bundled strategy implementation.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import tempfile
import unicodedata
import uuid
from pathlib import Path

import pandas as pd
import yaml

from ..backtest import CostModel, Sizing, run_backtest
from ..backtest.segments import segment_range
from ..external import fx_next_import as translator
from ..external.fx_next_fill import run_fx_next_backtest
from ..data import store


MAX_RULE_BYTES = 256 * 1024
MAX_PREVIEW_FILES = 4096
MAX_PREVIEW_BYTES = 4 * 1024 * 1024
_RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _load_strategy(rule_text: str):
    if not isinstance(rule_text, str) or not rule_text.strip():
        raise ValueError("請選擇 reviewed profile 的 rule.yaml")
    try:
        raw = rule_text.encode("utf-8", errors="strict")
    except UnicodeError:
        raise ValueError("rule.yaml 必須是有效 UTF-8") from None
    if len(raw) > MAX_RULE_BYTES:
        raise ValueError("rule.yaml 超過 256 KB")
    # This import is fixed repository code. translate() validates the full rule shape
    # and writes a constant strategy template, never source code from the upload.
    with tempfile.TemporaryDirectory(prefix="fx-external-rule-") as temp:
        root = Path(temp)
        rule_path = root / "rule.yaml"
        rule_path.write_bytes(raw)
        output = root / "fx_next_h1_sma"
        translator.translate(rule_path, output)
        strategy_path = output / "strategy.py"
        module_name = "_fx_external_reviewed_" + uuid.uuid4().hex
        spec = importlib.util.spec_from_file_location(module_name, strategy_path)
        if spec is None or spec.loader is None:
            raise ValueError("無法載入固定 translator 產生的策略")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        strategy = module.Strategy()
    return strategy, hashlib.sha256(raw).hexdigest(), module.PROFILE_ID


def preview(server, payload: dict) -> dict:
    """Read-only preflight for a dropped folder. Uploaded code is never executed."""
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        raise ValueError("請求內容須包含 files 陣列")
    files = payload["files"]
    if len(files) > MAX_PREVIEW_FILES:
        raise ValueError(f"資料夾預覽最多接受 {MAX_PREVIEW_FILES} 個檔案")
    indexed: dict[str, str] = {}
    total = 0
    warnings: list[str] = []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError("每個檔案都必須包含相對 path")
        name = item["path"].replace("\\", "/")
        parts = name.split("/")
        if (len(name) > 1024 or any(ord(ch) < 32 for ch in name) or name.startswith("/")
                or any(p in ("", ".", "..") for p in parts) or ":" in parts[0]):
            raise ValueError("檔案路徑必須是安全的相對路徑")
        if name in indexed:
            raise ValueError(f"檔案路徑重複：{name}")
        text = item.get("text")
        if text is not None and not isinstance(text, str):
            raise ValueError(f"{name} 的 text 必須是文字")
        encoded = text.encode("utf-8") if text is not None else b""
        total += len(encoded)
        if len(encoded) > MAX_RULE_BYTES or total > MAX_PREVIEW_BYTES:
            raise ValueError("資料夾預覽檔案超過大小上限")
        indexed[name] = text or ""
    rules = []
    parsed_by_path = {}
    unparsed_yaml = []
    for path, text in indexed.items():
        is_named_rule = path.rsplit("/", 1)[-1].lower() == "rule.yaml"
        if not is_named_rule and not path.lower().endswith((".yaml", ".yml")):
            continue
        try:
            if any(isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)) for token in yaml.scan(text)):
                raise ValueError("YAML anchors and aliases are not accepted")
            candidate = translator._normalize_yaml_keys(yaml.load(text, Loader=translator.UniqueLoader))
            parsed_by_path[path] = candidate
            if is_named_rule or (isinstance(candidate, dict) and {"family", "features", "entry", "source"}.issubset(candidate)):
                rules.append((path, text))
        except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
            if is_named_rule:
                rules.append((path, text))
                parsed_by_path[path] = exc
            elif path.lower().endswith((".yaml", ".yml")):
                unparsed_yaml.append(path)
    if not rules:
        warnings.append("找不到可辨識的 YAML 規則檔")
    strategies = []
    rule_paths = {path for path, _ in rules}
    for path, text in sorted(rules):
        parent = path.rpartition("/")[0]
        prefix = parent + "/" if parent else ""
        siblings = {p[len(prefix):]: value for p, value in indexed.items()
                    if p.startswith(prefix) and "/" not in p[len(prefix):]}
        parsed = parsed_by_path.get(path)
        title = parsed.get("title") if isinstance(parsed, dict) else None
        family = parsed.get("family") if isinstance(parsed, dict) else None
        name = title or family or (parent.rsplit("/", 1)[-1] if parent else "策略規則")
        modules = []
        missing = []
        reason = ""
        ready = False
        if isinstance(parsed, Exception):
            reason = "規則 YAML 無法安全解析：" + str(parsed)[:180]
            modules.append({"name": path.rsplit("/", 1)[-1], "status": "invalid", "detail": reason})
            component_rows = []
        else:
            component_rows = translator._components(parsed)
            ready = translator._is_profile(parsed)
            modules.append({"name": path.rsplit("/", 1)[-1],
                            "status": "supported" if ready else "unsupported",
                            "detail": "符合本機 importer reviewed profile" if ready else "未符合本機 importer 支援的完整 profile"})
            for component in component_rows:
                supported = component.get("supported") is True
                label = component.get("path", "未知組件")
                component_name = component.get("component")
                modules.append({"name": label,
                                "status": "supported" if supported else "unsupported",
                                "detail": f"{component_name}：{'本機有明確映射' if supported else '目前不支援此組件設定'}"})
            if not ready:
                diffs = translator._shape_differences(parsed, translator.EXPECTED_RULE)
                paths = [row.get("path", "規則") for row in diffs[:5]]
                reason = "規則不支援；差異欄位：" + "、".join(paths)
                unsupported = [row.get("path") for row in component_rows if not row.get("supported")]
                if unsupported:
                    reason += "；不支援組件：" + "、".join(unsupported[:4])
        # A dependency manifest may live at the export root while rule.yaml is in
        # a child folder. Only walk ancestors, so adjacent packages never cross-match.
        ancestors = [parent]
        while ancestors[-1]:
            ancestors.append(ancestors[-1].rpartition("/")[0])
        manifest_path = next((ancestor + ("/" if ancestor else "") + candidate
                              for ancestor in ancestors
                              for candidate in ("組件依賴.json", "dependencies.json", "依賴.json")
                              if ancestor + ("/" if ancestor else "") + candidate in indexed), None)
        dep_text = indexed.get(manifest_path) if manifest_path else None
        if dep_text is not None:
            try:
                deps = json.loads(dep_text)
                if not isinstance(deps, (list, dict)):
                    raise ValueError("dependencies.json 必須是陣列或物件")
                is_fx_manifest = (isinstance(deps, dict)
                                  and deps.get("artifact_type") == "strategy_component_dependency_manifest")
                modules.append({"name": manifest_path.rsplit("/", 1)[-1],
                                "status": "provided",
                                "detail": "fx-next 組件來源與指紋參照；不會載入插件或要求匯出引擎檔" if is_fx_manifest
                                else "依賴清單已提供；不會載入或執行插件"})
                if is_fx_manifest:
                    strategy_meta = deps.get("strategy")
                    manifest_family = strategy_meta.get("family") if isinstance(strategy_meta, dict) else None
                    schema_valid = isinstance(strategy_meta, dict) and isinstance(manifest_family, str)
                    if not schema_valid:
                        modules[-1] = {"name": manifest_path.rsplit("/", 1)[-1], "status": "invalid",
                                       "detail": "strategy 必須是含 family 的物件"}
                        missing.append("組件依賴清單格式無效：strategy 必須是含 family 的物件")
                    parsed_rule = parsed if isinstance(parsed, dict) else None
                    family_matches = (schema_valid and isinstance(parsed_rule, dict)
                                      and parsed_rule.get("family") == manifest_family)
                    if schema_valid and not family_matches:
                        modules.append({"name": "manifest.family", "status": "mismatch",
                                        "detail": "依賴清單 family 與該 rule.yaml 不同，未配對"})
                        missing.append("未找到與本規則 family 相符的組件依賴清單")
                    # The manifest's components are the actual requirements. Recognized
                    # component types have explicit local mappings; unknown types block.
                    mapped_types = {"bars", "indicator.sma", "indicator.atr",
                                    "expression.crossed_above", "expression.crossed_below",
                                    "entry.close_confirm", "stop.atr_multiple", "exit.target_r"}
                    declared = deps.get("components")
                    if family_matches and not isinstance(declared, list):
                        missing.append("組件依賴清單缺少有效的 components 陣列")
                        modules.append({"name": "components", "status": "invalid",
                                        "detail": "components 必須是陣列"})
                    elif family_matches:
                        for index, entry in enumerate(declared):
                            valid_entry = isinstance(entry, dict) and isinstance(entry.get("component"), str)
                            instances = entry.get("instances") if valid_entry else None
                            instance = entry.get("instance") if valid_entry else None
                            if ((instances is not None and (not isinstance(instances, list) or not all(isinstance(x, str) for x in instances)))
                                    or (instance is not None and not isinstance(instance, str))):
                                valid_entry = False
                            component_type = entry.get("component") if valid_entry else None
                            suffix = instance if isinstance(instance, str) else ",".join(instances or []) if valid_entry else ""
                            component_label = (f"{component_type} ({suffix})" if component_type and suffix
                                               else component_type if component_type else f"components[{index}]")
                            if not valid_entry:
                                modules.append({"name": component_label, "status": "invalid",
                                                "detail": "component 與 instance/instances 欄位格式無效"})
                                missing.append(component_label + "（依賴項格式無效）")
                                continue
                            if component_type in mapped_types:
                                modules.append({"name": component_label, "status": "mapped",
                                                "detail": "本機有明確組件映射"})
                            else:
                                modules.append({"name": component_label, "status": "unknown",
                                                "detail": "本機沒有此組件映射；同名檔案不代表可用"})
                                missing.append(component_label + "（本機無組件映射）")
                    # Upstream module hashes are evidence, not portable plugin files.
                    entries = []
                    implementation_modules = deps.get("implementation_modules", [])
                    if family_matches and not isinstance(implementation_modules, list):
                        modules.append({"name": "implementation_modules", "status": "invalid",
                                        "detail": "implementation_modules 必須是陣列"})
                        missing.append("implementation_modules 格式無效")
                        implementation_modules = []
                    if family_matches:
                        for entry in implementation_modules:
                            module_name = entry.get("module") if isinstance(entry, dict) else None
                            if module_name:
                                modules.append({"name": module_name, "status": "source-reference",
                                                "detail": "僅記錄 fx-next 引擎來源指紋，不要求匯出來源檔"})
                else:
                    entries = deps if isinstance(deps, list) else deps.get("dependencies", [])
                if not isinstance(entries, list):
                    raise ValueError("dependencies 欄位必須是陣列")
                for dependency in entries:
                    dep_name = dependency if isinstance(dependency, str) else None
                    if dep_name:
                        manifest_dir = manifest_path.rpartition("/")[0]
                        dep_path = dep_name.replace("\\", "/")
                        is_relative_safe = (not dep_path.startswith("/") and not ":" in dep_path
                                            and all(part not in ("", ".", "..") for part in dep_path.split("/")))
                        resolved_dep = (manifest_dir + "/" if manifest_dir else "") + dep_path
                        exists = is_relative_safe and resolved_dep in indexed
                        modules.append({"name": dep_name, "status": "unknown",
                                        "detail": "檔案存在，但沒有本機組件映射" if exists else "依賴檔未提供，且沒有本機組件映射"})
                        missing.append(dep_name + ("（有檔案但無本機映射）" if exists else "（依賴檔未提供）"))
                    else:
                        missing.append("unknown/無法辨識的依賴")
            except (ValueError, json.JSONDecodeError, RecursionError) as exc:
                modules.append({"name": "dependencies.json", "status": "invalid", "detail": str(exc)[:300]})
                missing.append("dependencies.json 格式無效")
        else:
            modules.append({"name": "dependencies.json", "status": "unknown", "detail": "未提供依賴清單；無法確認外部組件依賴"})
            if not ready:
                missing.append("依賴清單未提供（unknown）")
        strategies.append({"path": path, "name": name, "ready": ready and not missing,
                           "modules": modules, "missing": missing, "reason": reason})
    non_rules = [path for path in indexed if path not in rule_paths]
    if non_rules:
        warnings.append(f"有 {len(non_rules)} 個非規則檔案；未載入或執行任何附帶檔案")
    if unparsed_yaml:
        warnings.append(f"有 {len(unparsed_yaml)} 個其他 YAML 無法安全解析，未作規則預檢")
    return {"strategies": strategies, "warnings": warnings}


def _utc(value, field: str) -> pd.Timestamp:
    try:
        parsed = pd.Timestamp(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} 日期格式無效") from None
    if pd.isna(parsed):
        raise ValueError(f"{field} 日期格式無效")
    return parsed.tz_localize("UTC") if parsed.tzinfo is None else parsed.tz_convert("UTC")


def _resolve_interval(app, payload):
    segment = payload.get("segment", "tune")
    tune_start, tune_end = segment_range(app.segments, "tune")
    if segment == "tune":
        start, end = tune_start, tune_end
    elif segment == "custom":
        start, end = _utc(payload.get("start"), "開始"), _utc(payload.get("end"), "結束")
        if start < tune_start or (tune_end is None or end > tune_end):
            raise ValueError("自訂區間必須完整落在調參段內")
    else:
        raise ValueError("此驗證只開放調參段；保留段與驗證段不在本頁授權範圍")
    if start is None or end is None or start >= end:
        raise ValueError("回測區間須有有效開始與結束日期")
    # Do not load large input files for a request that is already known to be protected.
    holdout = app.segments.get("holdout")
    if holdout:
        h0 = _utc(holdout[0], "保留段開始")
        h1 = _utc(holdout[1], "保留段結束") if holdout[1] is not None else None
        if end > h0 and (h1 is None or start < h1):
            raise ValueError("所選區間與保留段重疊；本頁不允許執行保留段")
    return segment, start, end


def _storage_root(server) -> Path:
    from ..data import config
    return Path(getattr(server, "external_intake_root", None) or config.ROOT).resolve() / "data" / "external_intake" / "validations"


def _source_metadata(payload: dict) -> dict:
    """Validate display-only provenance; these values are never opened as paths."""
    metadata = {}
    if "source_name" in payload and payload["source_name"] is not None:
        name = payload["source_name"]
        if (not isinstance(name, str) or not name.strip() or len(name) > 255
                or any(ord(char) < 32 or ord(char) == 127 for char in name)):
            raise ValueError("source_name 必須是有效文字")
        metadata["source_name"] = unicodedata.normalize("NFC", name.strip())
    if "source_path" in payload and payload["source_path"] is not None:
        source_path = payload["source_path"]
        if not isinstance(source_path, str) or not source_path or len(source_path) > 1024:
            raise ValueError("source_path 必須是安全的相對路徑")
        source_path = unicodedata.normalize("NFC", source_path.replace("\\", "/"))
        parts = source_path.split("/")
        if (source_path.startswith("/") or any(part in ("", ".", "..") for part in parts)
                or ":" in parts[0]
                or any(ord(char) < 32 or ord(char) == 127 for char in source_path)):
            raise ValueError("source_path 必須是安全的相對路徑")
        metadata["source_path"] = "/".join(parts)
    return metadata


def _persist(server, record: dict) -> None:
    root = _storage_root(server)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{record['id']}.json"
    temp = root / f".{record['id']}.{uuid.uuid4().hex}.tmp"
    from ..backtest.ledger import _jsonable
    data = json.dumps(_jsonable(record), ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def list_validations(server) -> list[dict]:
    root = _storage_root(server)
    if not root.is_dir() or root.is_symlink():
        return []
    records = []
    for path in root.glob("[0-9a-f-]*.json"):
        if path.is_symlink() or not _RUN_ID.fullmatch(path.stem):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        records.append({key: record.get(key) for key in ("id", "created_at", "status", "mode", "tier", "symbol", "timeframe", "segment", "source_name", "source_path", "trade_count", "net_r_total")})
    return sorted(records, key=lambda item: item.get("created_at") or "", reverse=True)


def get_validation(server, record_id: str) -> dict | None:
    if not isinstance(record_id, str) or not _RUN_ID.fullmatch(record_id):
        return None
    root = _storage_root(server)
    path = root / f"{record_id}.json"
    if path.parent.is_symlink() or path.is_symlink():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


ENGINE_MODE = "fx-next-engine"
ENGINE_LIMITATIONS = [
    "另一引擎：由 fx-next 自己的引擎在獨立環境計算，不與本機結果混排。",
    "結果只在外部驗證頁顯示，不進篩選排名，也不進影子盤。",
    "只准讀調參段數據；觸及驗證段或保留段一律拒絕。",
    "成本、隔夜利息、品種規格都按 fx-next 自帶的品種檔；淨 R 是 fx-next 的結果 R。",
]


def engine_status(server=None) -> dict:
    """第二後端環境是否就緒（頁面用；不就緒時給可操作的提示，不拋錯）。"""
    from ..external import fx_next_backend
    try:
        state = fx_next_backend.availability()
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        return {"ready": False, "problems": [f"無法讀取第二後端設定：{exc}"]}
    return {"ready": state["ready"], "problems": state["problems"]}


def _engine_interval(app, payload) -> tuple[str, pd.Timestamp, pd.Timestamp]:
    """fx-next 原引擎以日期為界、結束日「含」；完整調參段＝調參段起點至調參段終點前留出期末延伸。"""
    from ..external.fx_next_backend import TAIL_DAYS
    segment = payload.get("segment", "tune")
    tune_start, tune_end = segment_range(app.segments, "tune")
    if segment == "tune":
        if tune_start is None or tune_end is None:
            raise ValueError("調參段設定不完整")
        return segment, tune_start, tune_end - pd.Timedelta(days=TAIL_DAYS)
    if segment == "custom":
        start, end = _utc(payload.get("start"), "開始").normalize(), _utc(payload.get("end"), "結束").normalize()
        if start < tune_start or tune_end is None or end > tune_end - pd.Timedelta(days=TAIL_DAYS):
            raise ValueError("自訂區間必須完整落在調參段內")
        if start > end:
            raise ValueError("回測區間須有有效開始與結束日期")
        return segment, start, end
    raise ValueError("此驗證只開放調參段；保留段與驗證段不在本頁授權範圍")


def validate_engine(server, payload: dict) -> dict:
    """以 fx-next 原引擎跑上傳的 YAML 規則；記錄獨立標示後端，不進篩選與影子。"""
    from ..external import fx_next_backend
    source_metadata = _source_metadata(payload)
    app = server.app
    rule_text = payload.get("rule_yaml")
    if not isinstance(rule_text, str) or not rule_text.strip():
        raise ValueError("請選擇 fx-next 規則 YAML")
    if len(rule_text.encode("utf-8", errors="replace")) > MAX_RULE_BYTES:
        raise ValueError("規則 YAML 超過 256 KB")
    tier = payload.get("tier", "normal")
    if tier not in ("normal", "double"):
        raise ValueError("成本 tier 只能選 normal 或 double")
    symbol = payload.get("symbol", "EURUSD")
    if not isinstance(symbol, str) or symbol not in app.symbols:
        raise ValueError("品種不在本機品種設定內")
    segment, start, end = _engine_interval(app, payload)
    try:
        result = fx_next_backend.run_rule_yaml(rule_text, symbol=symbol, start=start, end=end, tier=tier,
                                               data_dir=app.data_dir, segments=app.segments)
    except fx_next_backend.SegmentRefused as exc:
        raise ValueError(str(exc)) from None
    except fx_next_backend.BackendUnavailable as exc:
        raise RuntimeError(f"fx-next 原引擎尚未就緒：{exc}") from None
    except fx_next_backend.BackendError as exc:
        raise RuntimeError(str(exc)) from None
    runs = [{"version": r.get("version"), "tier": r.get("tier"), "trade_count": len(r.get("trades") or []),
             "stats": r.get("stats"), "engine_gap": r.get("engine_gap"), "diagnostics": r.get("diagnostics")}
            for r in result["runs"]]
    trades = result["trades"]
    net = [row["net_r"] for row in trades if row.get("net_r") is not None]
    record = {
        "id": str(uuid.uuid4()), "created_at": pd.Timestamp.now(tz="UTC").isoformat(), "status": "complete",
        "mode": ENGINE_MODE, "backend": result["backend"], "tier": tier, **source_metadata,
        "rule_sha256": result["rule_sha256"], "family": result.get("family"), "versions": result.get("versions"),
        "symbol": symbol, "timeframe": "規則自定", "segment": segment,
        "start": result["start"], "end": result["end"], "load_start": result["load_start"],
        "trade_count": len(trades), "net_r_total": sum(net) if net else 0.0,
        "runs": runs, "trades": trades,
        "fingerprints": {"upstream": result["upstream_fingerprint"], "lock_sha256": result["lock_sha256"],
                         "rule_sha256": result["rule_sha256"], "engine_code_sha256": result.get("engine_code_sha256")},
        "worker": {"python": result.get("worker_python"), "packages": result.get("worker_packages"),
                   "elapsed_s": result.get("elapsed_s")},
        "limitations": ENGINE_LIMITATIONS,
    }
    from .api import clean
    from ..backtest.ledger import _jsonable
    record = clean(_jsonable(record))
    _persist(server, record)
    return record


def validate(server, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("請求內容格式無效")
    if payload.get("mode") == ENGINE_MODE:
        return validate_engine(server, payload)
    source_metadata = _source_metadata(payload)
    app = server.app
    strategy, rule_sha256, profile_id = _load_strategy(payload.get("rule_yaml"))
    segment, start, end = _resolve_interval(app, payload)
    mode = payload.get("mode", "local")
    tier = payload.get("tier", "normal")
    if mode not in ("local", "fx-next"):
        raise ValueError("撮合模式只能選本機、fx-next 相容後端或 fx-next 原引擎")
    if tier not in ("normal", "double"):
        raise ValueError("成本 tier 只能選 normal 或 double")
    symbol, timeframe = "EURUSD", "H1"
    if symbol not in app.symbols:
        raise ValueError("本機品種設定缺少 EURUSD")
    try:
        from ..data.config import settings as load_settings
        settings = load_settings()
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        raise RuntimeError(f"無法讀取本機回測設定，未執行驗證：{exc}") from exc
    bt = settings.get("backtest") or {}
    floor_cfg = bt.get("spread_floor_pips") or {}
    if mode == "local":
        cost = CostModel(mode=bt.get("cost_model", "data"),
                         spread_pips=bt.get("spread_pips"),
                         slippage_pips=float(bt.get("slippage_pips", 0.0)),
                         commission_usd_per_lot=float(bt.get("commission_usd_per_lot", 0.0)),
                         trade_through_pips=float(bt.get("trade_through_pips", 0.0)),
                         spread_floor_pips=floor_cfg.get(symbol))
        if getattr(strategy, "backend", None) == "fx-next":
            raise ValueError("此策略使用相對止損止盈（RelativeOpen），只能在 fx-next 相容後端執行；請改選 fx-next 撮合模式")
    else:
        cost = CostModel(mode="data", spread_floor_pips=2.0)
    warm_days = int(bt.get("warmup_days", 30))
    warm = start - pd.Timedelta(days=max(1, warm_days))
    years = range(warm.year, end.year + 1)
    m1 = store.read_m1(app.data_dir, symbol, years=years)
    if m1.empty:
        raise ValueError(f"{symbol} 在所選區間及暖機期間沒有 M1 數據")
    m1 = m1[(m1["time"] >= warm) & (m1["time"] + pd.Timedelta(minutes=1) <= end)].reset_index(drop=True)
    run_rows = m1[(m1["time"] >= start) & (m1["time"] + pd.Timedelta(minutes=1) <= end)]
    if run_rows.empty:
        raise ValueError(f"{symbol} 在所選回測區間沒有 M1 數據")
    sizing_mode = bt.get("sizing", "risk")
    sizing = Sizing(sizing_mode, lots=float(bt.get("lots", 0.1)), risk_pct=float(bt.get("risk_pct", 1.0)))
    run_kwargs = dict(symbol=symbol, spec=app.symbols[symbol], timeframe=timeframe, start=start, end=end,
                      cost=cost, sizing=sizing, initial_balance=float(bt.get("initial_balance", 10000.0)),
                      segments=app.segments)
    if mode == "local":
        result = run_backtest(m1, strategy, **run_kwargs)
    else:
        result = run_fx_next_backtest(m1, strategy, fx_next_tier=tier, **run_kwargs)
    trades = []
    contract = float(app.symbols[symbol]["contract_size"])
    for number, trade in enumerate(result.trades, 1):
        row = dict(trade)
        if row.get("net_r") is None:
            risk = abs(float(row["entry_price"]) - float(row["initial_stop"])) * float(row.get("entry_lots", row["lots"])) * contract
            row["net_r"] = float(row["pnl_usd"]) / risk if risk else None
            row["r_multiple"] = row["net_r"]
        trades.append({"number": number, **row})
    params = dict(result.params)
    record = {
        "id": str(uuid.uuid4()), "created_at": pd.Timestamp.now(tz="UTC").isoformat(), "status": "complete",
        "mode": mode, "tier": tier if mode == "fx-next" else "local-default", "profile_id": profile_id,
        **source_metadata,
        "rule_sha256": rule_sha256, "symbol": symbol, "timeframe": timeframe, "segment": segment,
        "start": start.isoformat(), "end": end.isoformat(), "trade_count": len(trades),
        "net_r_total": sum(float(row["net_r"]) for row in trades if row.get("net_r") is not None),
        "params": params, "trades": trades, "rejects": result.rejects,
        "summary": {"balance": result.balance, "decisions": result.n_decisions,
                    "gross_r_total": None,
                    "cost_pips_total": sum(float(row.get("cost_pips", 0.0)) for row in trades),
                    "cost_usd_total": sum(float(row.get("cost_usd", 0.0)) for row in trades)},
        "limitations": ["此驗證只接受固定 translator 支援的 synthetic Golden H1 SMA profile。",
                        "保留段由本機 run_backtest／fx-next 相容後端共用的分段守衛保護。"],
    }
    from .api import clean
    from ..backtest.ledger import _jsonable
    record = clean(_jsonable(record))
    _persist(server, record)
    return record
