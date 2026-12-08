"""Read the sizing evidence for one operator-selected generation task."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path

from ..stratgen import sheet as sheets
from ..stratgen.freeze import FREEZE_NAME, read_freeze
from ..stratgen.sizing import DEFAULT, SizingError, effective_sizing, sheet_sizing, sizing_record
from . import state
from .review_calc import validate_manifest


def valid_range(window):
    if not isinstance(window, list) or len(window) != 2:
        return None
    try:
        return window if date.fromisoformat(window[0]) < date.fromisoformat(window[1]) else None
    except (TypeError, ValueError):
        return None


def _prior_range(verify):
    return valid_range(verify.get("range")) if isinstance(verify, dict) and verify.get("passed") is True else None


def manual_retry_range(st):
    """A previously confirmed verify stopped. Resuming it requires another operator confirmation."""
    if st.get("last_step") != "verify" or st.get("state") not in ("impl_blocked", "interrupted", "cancelled", "error"):
        return None
    if window := valid_range(st.get("manual_verify_range")):
        return window
    last = (st.get("steps") or [{}])[-1]
    if isinstance(last, dict) and last.get("failure_kind") == "manual_reverify":
        return valid_range(last.get("manual_verify_range"))
    return None


def candidate(st: dict) -> bool:
    """Check for an existing run the operator may inspect using its recorded period."""
    if manual_retry_range(st):
        return True
    steps = st.get("steps") or []
    last = steps[-1] if isinstance(steps, list) and steps and isinstance(steps[-1], dict) else {}
    sizing_block = st.get("state") == "impl_blocked" and last.get("failure_kind") == "verification_sizing"
    if st.get("state") not in ("review_mismatch", "review_unclear", "review_failed") and not sizing_block:
        return False
    return _prior_range(st.get("verify")) is not None


def current_default():
    from ..data import config
    return sizing_record(effective_sizing(None, config.settings()["backtest"]))


def list_hint(st, sheet, baseline=None, spec=None):
    """Compare known settings for navigation only. Never infer a historical receipt from today's default."""
    if not candidate(st):
        return False
    if st.get("state") == "impl_blocked" or manual_retry_range(st):
        return True
    if sheet is None:
        return False
    try:
        required = sheet_sizing(sheet, spec=spec)
    except SizingError:
        return True
    tracked = _active_value(st["verify"].get("verification_sizing"))
    if required is None and tracked is None:
        return False
    baseline = baseline or current_default()
    return (required.as_record() if required else baseline) != (tracked or baseline)


def _text(path: Path) -> str | None:
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _object(path: Path) -> dict:
    try:
        value = json.loads(_text(path) or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _active_value(raw) -> dict | None:
    if not isinstance(raw, dict) or raw.get("mode") not in ("risk", "fixed"):
        return None
    key = "risk_pct" if raw["mode"] == "risk" else "lots"
    value = raw.get(key)
    maximum = 100 if key == "risk_pct" else sys.float_info.max
    if type(value) not in (int, float) or not 0 < value <= maximum:
        return None
    return {"mode": raw["mode"], key: value}


def _same_instant(a, b) -> bool:
    def utc(raw):
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
    try:
        return utc(a) == utc(b)
    except (AttributeError, ValueError, TypeError):
        return False


def _identity(path):
    try:
        s = path.lstat()
        return (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    except OSError:
        return None


def _bundle_identity(sample):
    return tuple(_identity(sample.with_suffix(ext)) for ext in (".md", ".json", ".npz"))


@lru_cache(maxsize=24)
def _validated_manifest(sample, identity):
    if None in identity or validate_manifest(sample):
        return {}
    manifest = _object(sample.with_suffix(".json"))
    if _bundle_identity(sample) != identity:
        return {}
    context = manifest.get("platform_context") or {}
    sizing = _active_value(context.get("sizing")) if isinstance(context, dict) else None
    if sizing and "verification_sizing" in context and _active_value(context["verification_sizing"]) != sizing:
        sizing = None
    return {"symbol": manifest.get("symbol"), "tuning_start": manifest.get("tuning_start"),
            "end_exclusive": manifest.get("end_exclusive"), "sizing": sizing}


def file_stamp(d, st):
    paths = [d, d / state.STATE_NAME, d / sheets.SHEET_NAME, d / sheets.CODE_NAME, d / FREEZE_NAME,
             d / "校驗記錄.json", d / state.SOURCE_DIR, d / state.SOURCE_DIR / state.ORIGINAL_NAME, d / "抽查"]
    review = st.get("review") or {}
    for field in ("sample", "report"):
        name = review.get(field)
        if isinstance(name, str) and name.endswith(".md") and Path(name).name == name:
            path = d / "抽查" / name
            paths.extend([path, path.with_suffix(".json"), path.with_suffix(".npz")] if field == "sample" else [path])
    return tuple(_identity(path) for path in paths)


def _historical(d, st, hashes, window, symbol):
    summary = st.get("verify") or {}
    tracked = _active_value(summary.get("verification_sizing"))
    receipt = _object(d / "校驗記錄.json")
    period = receipt.get("data_range")
    matched = bool(isinstance(period, dict) and receipt.get("passed") is True and receipt.get("code") == d.name
                   and receipt.get("symbol") == symbol and receipt.get("n_trades") == summary.get("n_trades")
                   and all(receipt.get(k) == v for k, v in hashes.items())
                   and _same_instant(period.get("start"), window[0]) and _same_instant(period.get("end"), window[1]))
    recorded = _active_value(receipt.get("verification_sizing")) if matched else None
    if recorded and tracked and recorded != tracked:
        return None, "校驗收據與流程記錄不一致"
    if recorded or tracked:
        return recorded or tracked, "校驗記錄.json" if recorded else "上次流程校驗收據"
    if not matched:
        return None, "沒有可核對倉位的上次校驗收據"
    review = st.get("review") or {}
    sample_name = review.get("sample")
    if not isinstance(sample_name, str) or Path(sample_name).name != sample_name or not sample_name.endswith(".md"):
        return None, "舊校驗收據未記倉位，沒有關聯抽樣附件"
    sample = d / "抽查" / sample_name
    evidence = _text(sample)
    if not evidence or any(f"| {label} | `{hashes[key]}` |" not in evidence for key, label in
                           (("sheet_sha256", "規則單指紋"), ("code_sha256", "strategy.py 指紋"))):
        return None, "上次抽樣的規則單或程式指紋無法核對"
    manifest_path = sample.with_suffix(".json")
    identity = _bundle_identity(sample)
    manifest = _validated_manifest(sample, identity)
    if (f"`{manifest_path.name}`" not in evidence or manifest.get("symbol") != symbol
            or not _same_instant(manifest.get("tuning_start"), window[0])
            or not _same_instant(manifest.get("end_exclusive"), window[1])
            or _bundle_identity(sample) != identity):
        return None, "上次抽樣附件的指紋、品種或期間無法核對"
    if manifest.get("sizing"):
        return manifest["sizing"], f"上次抽樣附件 {manifest_path.name}（已核對校驗指紋及期間）"
    return None, "上次抽樣附件沒有可核對的有效倉位"


def _rules(sheet):
    result = []
    params = sheet.param_map()
    for rule in sheet.active_rules:
        if rule.section != "倉位":
            continue
        names = dict.fromkeys(sheets.BACKTICK_RE.findall(rule.full_text))
        referenced = [{"name": name, "value": params[name].default_raw, "source": params[name].source_raw}
                      for name in names if name in params]
        result.append({"id": rule.id, "text": rule.full_text, "source": rule.source, "params": referenced})
    return result


def inspect(d: Path, st: dict) -> dict | None:
    """Render the existing draft and return a revision binding an operator's confirmation to it."""
    verify = st.get("verify") or {}
    window = manual_retry_range(st) or _prior_range(verify)
    if window is None:
        return None
    if (d.is_symlink() or (d / FREEZE_NAME).is_symlink() or st.get("repair_pending_impl") or st.get("repair_pending_verify")
            or st.get("repair_verify_range") not in (None, window)):
        return None
    paths = (d / sheets.SHEET_NAME, d / sheets.CODE_NAME)
    if any(p.is_symlink() or not p.is_file() for p in paths):
        return None
    try:
        sheet = sheets.parse(paths[0])
        frozen = read_freeze(d)
        if sheet.info_value("狀態") != "草稿" or (frozen is not None and (not isinstance(frozen, dict) or frozen.get("corrupt"))):
            return None
        current = (frozen or {}).get("current")
        if current is not None and (not isinstance(current, dict) or int(sheet.version) <= int(current["version"])):
            return None
        hashes = {"sheet_sha256": sheets.sheet_sha256(paths[0]), "code_sha256": sheets.file_sha256(paths[1])}
    except (KeyError, OSError, ValueError, TypeError):
        return None
    error = None
    try:
        required = sheet_sizing(sheet)
    except SizingError as exc:
        required, error = None, str(exc)
    actual, evidence = _historical(d, st, hashes, window, sheet.info_value("品種"))
    original = _text(d / state.SOURCE_DIR / state.ORIGINAL_NAME)
    source = required.source if required else "規則單未明確指定"
    if required and "〔" not in source:
        source += "（出處未標明）"
    result = {"requirement": required.label if required else "待釐清" if error else DEFAULT,
              "source": source if not error else "規則單條款待釐清",
              "rules": _rules(sheet), "actual": actual, "evidence": evidence, "range": window,
              "source_text": original, "error": error}
    if not error:
        identity = [d.name, hashes, st.get("state"), st.get("updated"), verify, st.get("review"),
                    st.get("auto_freeze"), file_stamp(d, st), result]
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        result["revision"] = digest.hexdigest()
    return result
