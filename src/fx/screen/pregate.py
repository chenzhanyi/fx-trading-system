"""Optional pre-screen annotation based on frozen verification trade frequency."""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any


def _utc_date(value: Any) -> date:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, date):
        return value
    elif isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("日期格式無效")
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).date()


def projected_tune_trades(record: Any, tune_start: Any, tune_end: Any) -> float | None:
    """Scale verified trade count by UTC calendar-day interval lengths."""
    return _project(record, tune_start, tune_end)[1]


def _project(record: Any, tune_start: Any, tune_end: Any) -> tuple[int | None, float | None]:
    if not isinstance(record, dict):
        return None, None
    n = record.get("n_trades")
    data_range = record.get("data_range")
    if type(n) is not int or n < 0 or not isinstance(data_range, dict):
        return None, None
    try:
        verify_days = (_utc_date(data_range.get("end")) - _utc_date(data_range.get("start"))).days
        tune_days = (_utc_date(tune_end) - _utc_date(tune_start)).days
        if verify_days <= 0 or tune_days <= 0:
            return None, None
        projected = (n * tune_days) / verify_days
        return (verify_days, projected) if math.isfinite(projected) else (None, None)
    except (TypeError, ValueError, OverflowError):
        return None, None


def _positive(value: Any) -> bool:
    if type(value) is int:
        return value > 0
    if type(value) is not float or value <= 0:
        return False
    return math.isfinite(value)


def config(screen_cfg: Any) -> dict:
    """Validate the full screen configuration; only missing pregate defaults off."""
    if not isinstance(screen_cfg, dict):
        raise ValueError("screen 設定必須是物件")
    if "pregate" not in screen_cfg:
        return {"mode": "off"}
    raw = screen_cfg["pregate"]
    if not isinstance(raw, dict):
        raise ValueError("pregate 設定必須是物件")
    mode = raw.get("mode")
    if not isinstance(mode, str) or mode not in {"off", "report", "enforce"}:
        raise ValueError("pregate.mode 必須明確設定為 off、report 或 enforce")
    threshold = raw.get("min_projected_trades")
    if not _positive(threshold):
        raise ValueError("pregate.min_projected_trades 必須是正的有限數字")
    if type(threshold) is int:
        return {"mode": mode, "min_projected_trades": threshold}
    if not math.isfinite(threshold):
        raise ValueError("pregate.min_projected_trades 必須是有限數字")
    return {"mode": mode, "min_projected_trades": threshold}


def _unknown(reason: str) -> dict:
    return {"status": "unknown", "reason": reason}


def evaluate(code_dir: Any, *, frozen: Any, settings: Any) -> dict:
    """Evaluate record identity and projected frequency for the tune interval."""
    cfg = config(settings.get("screen", {}) if isinstance(settings, dict) else None)
    if cfg["mode"] == "off":
        return {"status": "off", "reason": "未啟用"}
    if not isinstance(frozen, dict):
        return _unknown("凍結 current 無效")
    ver = frozen.get("version")
    code_sha = frozen.get("code_sha256")
    sheet_sha = frozen.get("sheet_sha256")
    if type(ver) is not int or ver < 1:
        return _unknown("凍結版本無效")
    if not isinstance(code_sha, str) or not code_sha.strip() or not isinstance(sheet_sha, str) or not sheet_sha.strip():
        return _unknown("凍結指紋缺少 code_sha256 或 sheet_sha256")
    record_path = Path(code_dir) / "校驗記錄.json"
    try:
        if record_path.is_symlink():
            return _unknown("校驗記錄.json 是符號連結")
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except Exception:  # any malformed record (incl. RecursionError) must stay advisory: unknown
        return _unknown("無法讀取校驗記錄.json")
    if not isinstance(record, dict):
        return _unknown("校驗記錄格式無效")
    if type(record.get("version")) is not int or record.get("version") != ver:
        return _unknown("校驗記錄版本與凍結版本不符")
    if record.get("code_sha256") != code_sha or record.get("sheet_sha256") != sheet_sha:
        return _unknown("校驗記錄指紋與凍結指紋不符")
    if type(record.get("n_trades")) is not int or record["n_trades"] < 0:
        return _unknown("校驗記錄 n_trades 無效")
    tune = ((settings.get("segments") or {}).get("tune")
            if isinstance(settings, dict) and isinstance(settings.get("segments"), dict) else None)
    if not isinstance(record.get("data_range"), dict) or not isinstance(tune, (list, tuple)) or len(tune) != 2:
        return _unknown("校驗區間或 segments.tune 無效")
    verify_days, projected = _project(record, tune[0], tune[1])
    if verify_days is None or projected is None:
        return _unknown("校驗區間與 tune 區間都必須有正的 UTC 日數")
    threshold = cfg["min_projected_trades"]
    status = "pass" if projected >= threshold else "low"
    return {"status": status, "verify_trades": record["n_trades"], "verify_days": verify_days,
            "projected_tune_trades": projected, "threshold": threshold,
            "reason": "達到觸發頻率" if status == "pass" else "觸發頻率不足"}




def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def check_target(target: Any, *, option: Any, tune_range: Any, data_dir: Any,
                 progress: Any) -> dict | None:
    if isinstance(option, dict) and option == {"mode": "off"}:
        return None
    cfg = config({"pregate": option})
    if cfg["mode"] == "off":
        return None
    code_dir = Path(target.dir)
    try:
        freeze_path = code_dir / "凍結.json"
        if freeze_path.is_symlink():
            current = None
        else:
            payload = json.loads(freeze_path.read_text(encoding="utf-8"))
            current = payload.get("current") if isinstance(payload, dict) else None
    except Exception:  # malformed freeze file -> unknown, never abort screening
        current = None
    target_identity = {key: getattr(target, key, None) for key in ("version", "code_sha256", "sheet_sha256")}
    if (not isinstance(current, dict) or type(current.get("version")) is not int
            or current.get("version") != target_identity["version"]
            or current.get("code_sha256") != target_identity["code_sha256"]
            or current.get("sheet_sha256") != target_identity["sheet_sha256"]):
        verdict = _unknown("凍結 current 缺失、格式無效或與已驗證目標不符")
        frozen = None
    else:
        frozen = current
    settings = {"screen": {"pregate": option}, "segments": {"tune": tune_range}}
    if frozen is not None:
        try:
            verdict = evaluate(code_dir, frozen=frozen, settings=settings)
        except Exception as exc:  # pregate is advisory; unexpected input never blocks screening
            verdict = _unknown(f"預檢無法判定：{type(exc).__name__}")
    code = str(getattr(target, "code", code_dir.name))
    report = {"time": datetime.now(timezone.utc).isoformat(), "version": target_identity["version"],
              "code": code, "code_sha256": target_identity["code_sha256"],
              "sheet_sha256": target_identity["sheet_sha256"], "mode": cfg["mode"], **verdict}
    write_error = None
    try:
        _atomic_json(Path(data_dir) / "screen_pregate" / f"{code}.json", report)
    except OSError as exc:
        if cfg["mode"] == "enforce" and verdict.get("status") == "low":
            raise
        write_error = f"；預檢報告寫入失敗：{exc}"
    projected = verdict.get("projected_tune_trades")
    if verdict.get("status") == "unknown":
        line = f"觸發頻率預檢 {code}：資料未知（{verdict.get('reason', '原因不明')}）"
    else:
        relation = "≥" if projected >= verdict["threshold"] else "<"
        line = (f"觸發頻率預檢 {code}：驗證 {verdict['verify_trades']} 筆 / {verdict['verify_days']} 日，"
                f"折算調參段 {projected} 筆 {relation} {verdict['threshold']} 筆")
    if cfg["mode"] == "report":
        line += "（僅報告）"
    elif verdict.get("status") == "low":
        line += "；已跳過（觸發頻率不足），使用 --no-pregate 可略過預檢"
    if write_error:
        line += write_error
    if callable(progress):
        progress(line)
    return verdict
