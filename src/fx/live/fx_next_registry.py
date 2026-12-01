"""fx-next 實盤 lane 的登記表（實盤並軌 P2，只記不送）：config/fx_next_live.yaml。

每條管道釘死：規則檔（倉庫內、附 sha256）、版本名、品種、判定週期、上線時刻、上游 REVISION 與鎖定檔 sha256
（設計草案 §三.5），以及工作端回報的引擎碼 sha256（上游改引擎碼不改 REVISION 也照得出）、venv 已裝套件對
鎖定檔（工作端啟動時自查）。釘子任一不符 ⟹ 只有那條管道暫停並寫明原因，其他管道照跑。

格式（schema_version 1）::

    schema_version: 1
    pipelines:
      - id: test-fxnext-h1sma-eurusd     # 小寫英數、底線、連字號；測試管道必須以 test- 開頭（反之亦然）
        test: true
        strategy: golden_synth_h1_sma    # strategy_id = fxnext:<strategy>:<規則 sha 前 12 位>
        rule: config/fx_next_rules/golden_synth_h1_sma_eurusd.yaml
        rule_sha256: <64 hex>
        version: GOLDEN_SYNTH_H1_SMA-BASE
        symbol: EURUSD                   # 只收 EURUSD / XAUUSD（交叉盤要換算腿，不支援）
        source: fxcm-usdreal03           # 與影子 lane 同一個 MT4 行情來源（含 failover 路由）
        decision_timeframe: H1           # M5 M15 M30 H1 H4 D1
        go_live_utc: "2026-11-29T22:00:00+00:00"
        warmup_days: 200                 # 可省，預設 settings.fx_next_backend.warmup_days
        risk_pct: 1.0                    # 只寫進 risk_basis 供 P4 算手數；本階段不下單
        upstream: {revision: <40 hex>, lock_sha256: <64 hex>, engine_code_sha256: <64 hex>}
                                         # engine_code_sha256＝工作端 hello 回報的引擎碼雜湊（上游改了引擎碼不改
                                         # REVISION 也照得出）；正式管道必填，測試管道可省（省了就不比）
        compare:                         # 可省：紙上對照期（實盤並軌 P5；設計草案第九節）
          start_utc: "2026-11-29T22:00:00+00:00"   # 對照起點（須帶時區、整分鐘、不早於上線時刻）
          reference: offline             # offline＝同一段數據上的離線回測；colleague＝同事提供的記錄
                                         # （放在 data/live_compare/<管道>/reference/）；auto＝有同事記錄就用，否則離線
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yaml

from ..data import config
from .target_book import PIPELINE_ID

REGISTRY_NAME = "fx_next_live.yaml"
SUPPORTED_SYMBOLS = ("EURUSD", "XAUUSD")
#: 判定週期 → 名義長度（分鐘）。與上游 fx_features.build_timeframe_bars 同口徑：M5–H4 以 UTC 整點分桶，
#: D1 以紐約 17:00 分界。M1（每分鐘重跑）與 W1/MN1 不在 P2 範圍。
TIMEFRAME_MINUTES = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
STRATEGY_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
HEX64 = re.compile(r"[0-9a-f]{64}")
HEX40 = re.compile(r"[0-9a-f]{40}")
KEYS = {"id", "test", "strategy", "rule", "rule_sha256", "version", "symbol", "source", "decision_timeframe",
        "go_live_utc", "warmup_days", "risk_pct", "upstream", "compare"}
COMPARE_KEYS = {"start_utc", "reference"}
COMPARE_REFERENCES = ("offline", "colleague", "auto")


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class FxNextPipelineSpec:
    id: str
    test: bool
    strategy: str
    rule: Path
    rule_sha256: str
    version: str
    symbol: str
    source: str
    timeframe: str
    go_live: pd.Timestamp
    warmup_days: int
    risk_pct: float
    upstream_revision: str
    lock_sha256: str
    problem: str | None = None        # 登記本身不合格 ⟹ 這條管道暫停（理由寫這裡）
    compare: dict | None = None       # 紙上對照期：{start_utc: Timestamp(UTC), reference: offline|colleague|auto}
    engine_code_sha256: str | None = None   # 上游引擎碼（工作端回報）的釘子；None＝不比（只限測試管道）

    @property
    def strategy_id(self) -> str:
        return f"fxnext:{self.strategy}:{self.rule_sha256[:12]}"


def registry_path() -> Path:
    env = os.environ.get("FX_FXNEXT_REGISTRY")
    return Path(env) if env else config.CONFIG_DIR / REGISTRY_NAME


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _bad(entry: dict, index: int, reason: str, default_warmup: int) -> FxNextPipelineSpec:
    pid = entry.get("id") if isinstance(entry, dict) and isinstance(entry.get("id"), str) else f"#{index}"
    return FxNextPipelineSpec(pid, False, "", Path(), "", "", "", "", "", pd.Timestamp(0, tz="UTC"),
                              default_warmup, 0.0, "", "", problem=reason)


def _parse(entry, index: int, default_warmup: int) -> FxNextPipelineSpec:
    if not isinstance(entry, dict):
        raise ValueError("登記項必須是映射")
    extra = set(entry) - KEYS
    if extra:
        raise ValueError(f"未知欄位 {sorted(extra)}")
    pid = entry.get("id")
    if not isinstance(pid, str) or not PIPELINE_ID.fullmatch(pid):
        raise ValueError("id 須為 1–48 個小寫英數字、底線或連字號")
    test = entry.get("test", False)
    if not isinstance(test, bool) or test != pid.startswith("test-"):
        raise ValueError("測試管道必須 test: true 且 id 以 test- 開頭；正式管道兩者皆不可")
    strategy = entry.get("strategy")
    if not isinstance(strategy, str) or not STRATEGY_RE.fullmatch(strategy):
        raise ValueError("strategy 須為小寫英數字與底線")
    rule = entry.get("rule")
    if not isinstance(rule, str) or not rule:
        raise ValueError("缺 rule（倉庫內規則檔路徑）")
    rule_path = Path(rule)
    rule_path = rule_path if rule_path.is_absolute() else config.ROOT / rule_path
    rule_sha = entry.get("rule_sha256")
    if not isinstance(rule_sha, str) or not HEX64.fullmatch(rule_sha):
        raise ValueError("rule_sha256 須為 64 位小寫十六進位")
    version = entry.get("version")
    if not isinstance(version, str) or not version or version != version.strip():
        raise ValueError("缺 version（規則展開後的版本名）")
    symbol = entry.get("symbol")
    if symbol not in SUPPORTED_SYMBOLS:
        raise ValueError(f"品種只支援 {'/'.join(SUPPORTED_SYMBOLS)}（交叉盤需要換算腿，P2 不支援）")
    source = entry.get("source")
    if not isinstance(source, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", source):
        raise ValueError("source 須為行情來源代號（例如 fxcm-usdreal03）")
    tf = entry.get("decision_timeframe")
    if tf not in TIMEFRAME_MINUTES:
        raise ValueError(f"判定週期只支援 {' '.join(TIMEFRAME_MINUTES)}")
    try:
        go_live = pd.Timestamp(entry.get("go_live_utc"))
    except (TypeError, ValueError):
        raise ValueError("go_live_utc 格式無效") from None
    if go_live.tzinfo is None or go_live != go_live.floor("min"):
        raise ValueError("go_live_utc 須帶時區且為整分鐘")
    warmup = entry.get("warmup_days", default_warmup)
    if isinstance(warmup, bool) or not isinstance(warmup, int) or not 1 <= warmup <= 400:
        raise ValueError("warmup_days 須為 1–400 的整數")
    risk = entry.get("risk_pct", 1.0)
    if isinstance(risk, bool) or not isinstance(risk, (int, float)) or not 0 < float(risk) <= 5:
        raise ValueError("risk_pct 須在 (0, 5]")
    up = entry.get("upstream")
    if not isinstance(up, dict) or not {"revision", "lock_sha256"} <= set(up) \
            or set(up) - {"revision", "lock_sha256", "engine_code_sha256"} \
            or not isinstance(up["revision"], str) or not HEX40.fullmatch(up["revision"]) \
            or not isinstance(up["lock_sha256"], str) or not HEX64.fullmatch(up["lock_sha256"]):
        raise ValueError("upstream 須為 {revision: 40 位十六進位, lock_sha256: 64 位十六進位, "
                         "engine_code_sha256: 64 位十六進位}")
    code = up.get("engine_code_sha256")
    if code is not None and (not isinstance(code, str) or not HEX64.fullmatch(code)):
        raise ValueError("upstream.engine_code_sha256 須為 64 位小寫十六進位")
    if code is None and not test:
        raise ValueError("正式管道須釘 upstream.engine_code_sha256（工作端回報的引擎碼雜湊）")
    compare = _parse_compare(entry.get("compare"), go_live) if "compare" in entry else None
    return FxNextPipelineSpec(pid, test, strategy, rule_path, rule_sha, version, symbol, source, tf,
                              go_live.tz_convert("UTC"), warmup, float(risk), up["revision"], up["lock_sha256"],
                              compare=compare, engine_code_sha256=code)


def _parse_compare(raw, go_live: pd.Timestamp) -> dict:
    if not isinstance(raw, dict) or set(raw) - COMPARE_KEYS:
        raise ValueError(f"compare 須為映射，只收 {sorted(COMPARE_KEYS)}")
    try:
        start = pd.Timestamp(raw.get("start_utc"))
    except (TypeError, ValueError):
        raise ValueError("compare.start_utc 格式無效") from None
    if pd.isna(start) or start.tzinfo is None or start != start.floor("min"):
        raise ValueError("compare.start_utc 須帶時區且為整分鐘")
    if start < go_live:
        raise ValueError("compare.start_utc 不得早於上線時刻")
    ref = raw.get("reference", "auto")
    if ref not in COMPARE_REFERENCES:
        raise ValueError(f"compare.reference 只能是 {'/'.join(COMPARE_REFERENCES)}")
    return {"start_utc": start.tz_convert("UTC"), "reference": ref}


def load_registry(path: Path | None = None, settings: dict | None = None) -> list[FxNextPipelineSpec]:
    """讀登記表。整檔格式錯 ⟹ RegistryError；單項錯 ⟹ 該項帶 problem（暫停），其他照常。"""
    path = registry_path() if path is None else Path(path)
    settings = config.settings() if settings is None else settings
    default_warmup = int((settings.get("fx_next_backend") or {}).get("warmup_days", 200))
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RegistryError(f"無法讀登記表 {path}：{exc}") from None
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("pipelines"), list):
        raise RegistryError("登記表須為 schema_version: 1 並有 pipelines 列表")
    out, seen = [], set()
    for index, entry in enumerate(raw["pipelines"], 1):
        try:
            spec = _parse(entry, index, default_warmup)
        except ValueError as exc:
            spec = _bad(entry, index, f"登記不合格：{exc}", default_warmup)
        if spec.id in seen:
            raise RegistryError(f"管道代號重複：{spec.id}")
        seen.add(spec.id)
        out.append(spec)
    return out


def upstream_pins(upstream_root: Path) -> dict:
    """上游現況：src/fx/REVISION 與 requirements.lock 的 sha256（缺檔即 None）。"""
    root = Path(upstream_root)
    rev = root / "src" / "fx" / "REVISION"
    lock = root / "requirements.lock"
    return {"revision": rev.read_text(encoding="utf-8").strip() if rev.is_file() else None,
            "lock_sha256": sha256_file(lock) if lock.is_file() else None}


def pin_problems(spec: FxNextPipelineSpec, current: dict) -> list[str]:
    """版本釘子不符的原因（空列表＝可運行）。"""
    if spec.problem:
        return [spec.problem]
    out = []
    if current.get("revision") != spec.upstream_revision:
        out.append(f"上游 REVISION 不符：登記 {spec.upstream_revision[:12]}，現為 {str(current.get('revision'))[:12]}")
    if current.get("lock_sha256") != spec.lock_sha256:
        out.append(f"上游鎖定檔 sha256 不符：登記 {spec.lock_sha256[:12]}，現為 {str(current.get('lock_sha256'))[:12]}")
    if not spec.rule.is_file():
        out.append(f"規則檔不存在：{spec.rule}")
    elif sha256_file(spec.rule) != spec.rule_sha256:
        out.append("規則檔內容與登記的 sha256 不符")
    return out
