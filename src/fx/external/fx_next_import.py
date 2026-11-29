"""Translate one reviewed fx-next golden profile into a review-only draft.

Core of scripts/import_fx_next_strategy.py (kept there as a thin CLI shell).
The emitted strategy returns ``RelativeOpen`` and runs only on the fx-next compatible
backend (fx.external.fx_next_fill.run_fx_next_backtest), never on the local engine.

The translator accepts formatting and review-metadata changes around one exact executable
rule shape. It does not import or execute the source project, and refuses unsupported fields.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
EXPECTED_RULE_SHA256 = "386c5d793525f68645e13821130c8c8c7657578fab2c4eb5363be6551c2ae70f"
PROFILE_ID = "fx-next-golden-synth-h1-sma-eurusd-v1"
EXPECTED_RULE = {
    "family": "GOLDEN_SYNTH_H1_SMA", "title": "黃金樣本 H1 均線交叉",
    "source": {"material": "SYNTH", "version": 1, "ideas": ["I01"]}, "status": "frozen",
    "calendar": {"day_boundary": "America/New_York 17:00", "skip_weekend_named_days": True,
                 "anchor": {"tz": "America/New_York", "time": "17:00"}},
    "holding": {"mode": "multi_day", "max_days": 3, "weekend": "hold"},
    "features": {"bh": {"type": "bars", "timeframe": "H1"},
                  "f5": {"type": "indicator", "kind": "sma", "length": 5, "on": "bh"},
                  "s20": {"type": "indicator", "kind": "sma", "length": 20, "on": "bh"},
                  "atr14": {"type": "indicator", "kind": "atr", "length": 14, "on": "bh"}},
    "direction": "both", "entry": {"type": "close_confirm", "timeframe": "H1",
                                      "long_when": "crossed_above(f5, s20)",
                                      "short_when": "crossed_below(f5, s20)"},
    "stop": {"type": "atr_multiple", "length": 14, "k": 1.5, "timeframe": "H1"},
    "exits": [{"type": "target_r", "k": 2.0}],
    "versions": {"name": "GOLDEN_SYNTH_H1_SMA-{V}", "axes": {"V": {"BASE": {}}}},
}
UPSTREAM_HASHES = {
    "src/fx/core/engine/fx_engine.py": "65c69865b1f0e7dc0e73274dcffe1b2f20725d42c0376975c851c4b3c8c0a6da",
    "src/fx/core/engine/fx_features.py": "0c93cac2aeb7fcbc07affc21b6c353bc1ed0787c9f6b58dfa502715c143c4ad4",
    "src/fx/core/engine/fx_expr.py": "69c08e3d64e2117e37450d138c69ae4eb025f2501c477533e1cc7e31e43de49e",
    "src/fx/core/engine/fx_spec.py": "ffce4eb0e57d105f27774de5d4c3967d01aeceae249cb387e88c7b371b8ea3cc",
}


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in result:
                raise ValueError(f"duplicate YAML mapping key: {key!r}")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


UniqueLoader.add_constructor("tag:yaml.org,2002:map", UniqueLoader.construct_mapping)

STRATEGY = '''"""Deterministic draft translation of the fx-next synthetic H1 SMA golden profile.

This is an illustrative, review-only draft. It is not a production strategy and is
not claimed behaviorally equivalent where the local engine lacks source semantics.

BACKEND: fx-next compatible backend ONLY. Entries are RelativeOpen (stop/target distances
anchored to the actual fill); run it with fx.external.fx_next_fill.run_fx_next_backtest.
The local engine (fx.backtest.run_backtest) rejects RelativeOpen, so do not freeze, verify
or shadow-run this file as a local strategy.
"""
from __future__ import annotations

from fx.backtest.strategy import Close
from fx.external.fx_next_fill import RelativeOpen
from fx.indicators import atr, sma

DEFAULTS = {"fast": 5, "slow": 20, "atr_n": 14, "atr_mult": 1.5, "rr": 2.0,
            "max_days": 3, "day_hour": 17, "weekdays": 5, "week_length": 7}
RANGES = {"fast": (5, 5), "slow": (20, 20), "atr_n": (14, 14), "atr_mult": (1.5, 1.5),
          "rr": (2.0, 2.0), "max_days": (3, 3), "day_hour": (17, 17),
          "weekdays": (5, 5), "week_length": (7, 7)}
PROFILE_ID = "fx-next-golden-synth-h1-sma-eurusd-v1"


def _trading_day_number(timestamp, boundary_hour):
    local = timestamp.tz_convert("America/New_York")
    return local.date().toordinal() + int(local.hour >= boundary_hour)


def _days_later(day, count, weekdays, week_length):
    current = day
    found = 0
    while found < count:
        current += 1
        if (current - 1) % week_length < weekdays:
            found += 1
    return current


class Strategy:
    backend = "fx-next"  # only runs on the fx-next compatible backend
    title = "fx-next 黃金合成樣本 H1 SMA"
    param_labels = {"fast": "快線根數", "slow": "慢線根數", "atr_n": "ATR 根數",
                    "atr_mult": "止損 ATR 倍數", "rr": "止盈風險倍數", "max_days": "最長持倉交易日",
                    "day_hour": "紐約交易日分界鐘點", "weekdays": "每週可交易日數",
                    "week_length": "每週日曆日數"}
    indicator_labels = {"fast": "快線原值", "slow": "慢線原值", "fast_prev": "前根快線原值",
                        "slow_prev": "前根慢線原值", "atr": "ATR14（Bid）", "close": "Bid 收盤"}

    def __init__(self, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"unsupported parameters: {sorted(unknown)}")
        values = {**DEFAULTS, **params}
        for name, (low, high) in RANGES.items():
            value = values[name]
            if isinstance(DEFAULTS[name], int):
                if isinstance(value, bool) or int(value) != float(value):
                    raise ValueError(f"{name} must be an integer")
                value = int(value)
            else:
                value = float(value)
            if not low <= value <= high:
                raise ValueError(f"{name} outside reviewed profile")
            values[name] = value
        self.params = values

    def on_bar(self, ctx):
        p = self.params
        need = max(p["slow"], p["atr_n"]) + 1
        bars = ctx.bars("H1", need)
        if len(bars) < need:  # [F1]
            return None
        close = bars["bid_close"].to_numpy()
        fast, slow = sma(close, p["fast"]), sma(close, p["slow"])
        fast_now, slow_now = float(fast[-1]), float(slow[-1])
        fast_prev, slow_prev = float(fast[-2]), float(slow[-2])
        crossed_up = fast_now > slow_now and fast_prev <= slow_prev  # [E1]
        crossed_down = fast_now < slow_now and fast_prev >= slow_prev  # [E2]
        indicators = {"fast": float(fast[-1]), "slow": float(slow[-1]),
                      "fast_prev": float(fast[-2]), "slow_prev": float(slow[-2]),
                      "close": float(close[-1])}
        position = ctx.position
        if position is not None:
            signal_time = bars["close_time"].iloc[-1]
            signal_day = _trading_day_number(signal_time, p["day_hour"])
            expiry_day = _days_later(_trading_day_number(position.entry_time, p["day_hour"]),
                                     p["max_days"], p["weekdays"], p["week_length"])
            if signal_day >= expiry_day:
                return Close("max NY trading days", indicators=indicators)  # [X2]
            return None
        if not (crossed_up or crossed_down):
            return None
        signal_time = bars["close_time"].iloc[-1]
        day_number = _trading_day_number(signal_time, p["day_hour"])
        if (day_number - 1) % p["week_length"] >= p["weekdays"]:  # [E3]
            return None
        # Upstream SMA/ATR consume Bid OHLC. Distances are in price units and
        # the fx-next compatible backend anchors them to the actual entry fill.
        value_atr = atr(bars["bid_high"].to_numpy(), bars["bid_low"].to_numpy(), close, p["atr_n"])
        if value_atr <= 0 or value_atr != value_atr:  # [F1]
            return None
        distance = p["atr_mult"] * value_atr
        indicators["atr"] = float(value_atr)
        if crossed_up:
            return RelativeOpen("long", stop_distance=distance, target_distance=p["rr"] * distance, indicators=indicators)  # [S1] [X1] [P1]
        return RelativeOpen("short", stop_distance=distance, target_distance=p["rr"] * distance, indicators=indicators)  # [S1] [X1] [P1]
'''

RULESHEET = '''# fx-next 黃金合成樣本 H1 SMA

## 基本信息

| 項目 | 內容 |
|---|---|
| 名稱 | fx-next 黃金合成樣本 H1 SMA |
| 代號 | fx_next_h1_sma |
| 版本 | 1 |
| 品種 | EURUSD |
| 判定週期 | H1 |
| 類型 | 波段 |
| 狀態 | 草稿 |
| 撮合後端 | 只能在 fx-next 相容後端執行（RelativeOpen 相對止損止盈）；本機引擎不支援，不可凍結或影子運行 |
| 價格口徑 | SMA 使用 Bid 收盤，ATR 使用 Bid 高低收；ATR 倍數距離以價格單位傳入，fx-next 相容後端按實際成交價錨定止損與止盈 |
| 點 | 1 點 = 0.0001 |
| 取整 | EURUSD Bid/Ask 報價按 5 位小數四捨五入；Bid ATR 距離及止損/止盈水準不再取整；SMA 交叉比較依原值 |

## 來源

- `來源/original_rule.yaml`：fx-next 合成黃金測試規則；非生產策略。

此合成規則在 H1 上以 `fast`／`slow` 均線交叉做多或做空，初始止損為 `atr_n` 根 ATR 的 `atr_mult` 倍，止盈為 `rr` R。持倉最長 `max_days` 個紐約交易日，跨週末持有，週末命名交易日不開倉。

## 定義

無。

## 入場

- **E1**〔原文〕H1 已收盤 K 線上，當前 `fast` SMA 高於 `slow` SMA 且前一根 `fast` SMA 不高於 `slow` SMA 時，做多。
- **E2**〔原文〕H1 已收盤 K 線上，當前 `fast` SMA 低於 `slow` SMA 且前一根 `fast` SMA 不低於 `slow` SMA 時，做空。SMA 使用 Bid 收盤價；線值以原值比較。
- **E3**〔原文〕只有空倉時開倉。交易日按 America/New_York `day_hour` 時分界；命名為星期六或星期日的交易日不開倉。每 `week_length` 日曆日中有 `weekdays` 個可交易日。

做多：E1、E3、F1 同時成立。做空：E2、E3、F1 同時成立。

## 過濾

- **F1**〔AI補完〕H1 回看少於 `slow + 1` 根，或 `atr_n` 根 ATR 不為正有限值時不開倉。

## 止損

- **S1**〔原文〕止損距離為信號 H1 K 線收盤時可用的 Bid ATR(`atr_n`) × `atr_mult`，以價格單位計算；本地譯稿把此距離交由 fx-next 相容後端按實際入場成交價錨定。持倉期間不移動。

## 止盈與出場

- **X1**〔原文〕固定止盈距離為初始止損距離 × `rr`，按入場方向放在盈利一側；本地譯稿把此距離交由 fx-next 相容後端按實際入場成交價錨定。
- **X2**〔原文〕最長持倉為入場交易日後 `max_days` 個可交易日的 America/New_York `day_hour` 時分界；跨週末持有。本地譯稿在首個 H1 決策時刻檢查到期。

## 倉位

- **P1**〔AI補完〕手數由回測設定決定。

## 參數表

| 名稱 | 預設值 | 允許範圍 | 含義 | 出處 |
|---|---:|---|---|---|
| fast | 5 | 固定 | 快線根數 | 〔原文〕 |
| slow | 20 | 固定 | 慢線根數 | 〔原文〕 |
| atr_n | 14 | 固定 | ATR 根數 | 〔原文〕 |
| atr_mult | 1.5 | 固定 | 止損距離的 ATR 倍數 | 〔原文〕 |
| rr | 2.0 | 固定 | 止盈風險倍數 | 〔原文〕 |
| max_days | 3 | 固定 | 最大持倉交易日數 | 〔原文〕 |
| day_hour | 17 | 固定 | America/New_York 交易日分界鐘點 | 〔原文〕 |
| weekdays | 5 | 固定 | 星期一至星期五可交易日數 | 〔原文〕 |
| week_length | 7 | 固定 | 每週日曆日數 | 〔原文〕 |

## 所需數據

| 週期 | 回看根數 | 用途 |
|---|---:|---|
| H1 | `max(slow, atr_n) + 1` | SMA交叉與 ATR |

## 未決問題
- **Q2**〔必答〕〔引擎缺口〕本地策略只在 H1 收盤回調，可延遲執行 NY `day_hour` 時分的精確持倉到期平倉；譯稿在第一個可用 H1 決策收盤平倉。
  - 原話：`holding.max_days` 與紐約 `day_boundary`。
  - 現狀：本地策略以 H1 決策收盤回調發出時間出場指令。
  - 選項：接受首個可用 H1 回調出場；或停止此轉譯直到本地引擎支援精確分界出場。

## 裁定記錄

- **Q1**（2026-11-29）用戶裁定：保留來源的實際成交價錨定語義。策略在信號時以 Bid H1 ATR 算出價格單位的止損距離及 `rr` 目標距離並交由引擎按實際成交價建立價格水準；距離及價格水準不按 tick 取整。本地成本模型與來源可能不同，因此不宣稱完整回測結果 parity。

## AI 補完記錄

- **F1**（2026-11-29）補了 ATR 無效時不開倉，因止損距離無法計算；依據是來源的 ATR 止損距離需求。
- **參數 max_days、day_hour、weekdays、week_length**（2026-11-29）把來源多日持倉及 NY 換日設定列為固定參數，保留其值和規則引用。
- **P1**（2026-11-29）沿用本地回測手數設定，因來源規則未指定手數。

## 凍結記錄

無。本稿為待審草稿，未凍結。
'''


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _components(rule: object) -> list[dict]:
    if not isinstance(rule, dict):
        return []
    result = []
    features = rule.get("features")
    if not isinstance(features, dict):
        result.append({"path": "features", "component": features, "supported": False, "reason": "features must be a mapping"})
        features = {}
    for alias, spec in features.items():
        if not isinstance(alias, str) or not isinstance(spec, dict):
            result.append({"path": f"features.{alias}", "component": spec, "supported": False, "reason": "feature declaration must be a mapping"})
            continue
        result.append({"path": f"features.{alias}", "component": spec.get("kind", spec.get("type")), "supported": spec.get("type") in ("bars", "indicator") and spec.get("kind", "") in ("sma", "atr", "")})
    entry = rule.get("entry")
    if entry is not None and not isinstance(entry, dict):
        result.append({"path": "entry", "component": entry, "supported": False, "reason": "entry must be a mapping"})
    if isinstance(entry, dict):
        result.append({"path": "entry", "component": entry.get("type"), "supported": entry.get("type") == "close_confirm"})
        for direction, component in (("long_when", "crossed_above"), ("short_when", "crossed_below")):
            if direction in entry:
                result.append({"path": f"entry.{direction}", "component": component,
                               "expression": entry[direction], "supported": entry[direction] == EXPECTED_RULE["entry"][direction]})
        if "filters" in entry:
            result.append({"path": "entry.filters", "component": entry["filters"], "supported": False,
                           "library_version": entry.get("library_version") or (entry["filters"].get("library_version") if isinstance(entry["filters"], dict) else None),
                           "def_hash": entry.get("def_hash") or (entry["filters"].get("def_hash") if isinstance(entry["filters"], dict) else None),
                           "reason": "no local mapping for external filter/plugin library_version or def_hash"})
    stop = rule.get("stop")
    if stop is not None and not isinstance(stop, dict):
        result.append({"path": "stop", "component": stop, "supported": False, "reason": "stop must be a mapping"})
    if isinstance(stop, dict):
        result.append({"path": "stop", "component": stop.get("type"), "supported": stop.get("type") == "atr_multiple"})
    exits = rule.get("exits") or []
    if not isinstance(exits, list):
        result.append({"path": "exits", "component": exits, "supported": False, "reason": "exits must be a list"})
        exits = []
    for index, item in enumerate(exits):
        if isinstance(item, dict):
            result.append({"path": f"exits[{index}]", "component": item.get("type"), "supported": item.get("type") == "target_r"})
    result.append({"path": "calendar", "component": "NY17 named weekdays / skip_weekend_named_days", "supported": rule.get("calendar") == {"day_boundary": "America/New_York 17:00", "skip_weekend_named_days": True, "anchor": {"tz": "America/New_York", "time": "17:00"}}})
    result.append({"path": "holding", "component": "multi_day max_days weekend=hold", "supported": rule.get("holding") == {"mode": "multi_day", "max_days": 3, "weekend": "hold"}})
    return result


def _shape_differences(actual, expected, path="rule"):
    differences = []
    if isinstance(actual, dict) and isinstance(expected, dict):
        for key in sorted(set(actual) | set(expected), key=str):
            child = f"{path}.{key}"
            if key not in actual:
                differences.append({"path": child, "expected": expected[key], "observed": "<missing>"})
            elif key not in expected:
                differences.append({"path": child, "expected": "<unsupported>", "observed": actual[key]})
            else:
                differences.extend(_shape_differences(actual[key], expected[key], child))
    elif isinstance(actual, list) and isinstance(expected, list):
        if len(actual) != len(expected):
            differences.append({"path": path, "expected_length": len(expected), "observed_length": len(actual)})
        for index, (a, e) in enumerate(zip(actual, expected)):
            differences.extend(_shape_differences(a, e, f"{path}[{index}]"))
    elif type(actual) is not type(expected) or actual != expected:
        differences.append({"path": path, "expected": expected, "observed": actual})
    return differences


def _normalize_yaml_keys(value):
    """Undo YAML 1.1's parsing of the unquoted feature key ``on`` as boolean true."""
    if isinstance(value, list):
        return [_normalize_yaml_keys(item) for item in value]
    if isinstance(value, dict):
        normalized = {}
        for key, item in value.items():
            name = "on" if type(key) is bool and key is True else key
            if name in normalized:
                raise ValueError(f"duplicate normalized YAML key: {name!r}")
            normalized[name] = _normalize_yaml_keys(item)
        return normalized
    return value


def _same_shape(actual, expected):
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return (actual.keys() == expected.keys()
                and all(_same_shape(actual[key], expected[key]) for key in expected))
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(_same_shape(a, b) for a, b in zip(actual, expected))
    return actual == expected


def _is_profile(rule):
    if not isinstance(rule, dict):
        return False
    if not all(isinstance(key, str) for key in rule):
        return False
    if not {"family", "title", "source", "status", "versions"}.issubset(rule):
        return False
    allowed = set(EXPECTED_RULE)
    if set(rule) != allowed:
        return False
    if not isinstance(rule["family"], str) or not rule["family"].strip():
        return False
    if (not isinstance(rule["title"], str) or not rule["title"].strip()
            or any(ord(character) < 32 for character in rule["title"]) or "|" in rule["title"]):
        return False
    if not isinstance(rule["status"], str):
        return False
    if (not isinstance(rule["source"], dict) or not all(isinstance(key, str) for key in rule["source"])
            or set(rule["source"]) != set(EXPECTED_RULE["source"])):
        return False
    if (not isinstance(rule["source"].get("material"), str)
            or type(rule["source"].get("version")) not in (int, str)):
        return False
    if not isinstance(rule["source"].get("ideas"), list) or not all(isinstance(x, str) for x in rule["source"]["ideas"]):
        return False
    if (not isinstance(rule["versions"], dict) or not all(isinstance(key, str) for key in rule["versions"])
            or set(rule["versions"]) != {"name", "axes"}):
        return False
    if not isinstance(rule["versions"]["name"], str):
        return False
    # Source label, family/title/status and version display name are non-executable metadata.
    execution = dict(rule)
    execution["family"] = EXPECTED_RULE["family"]
    execution["title"] = EXPECTED_RULE["title"]
    execution["source"] = EXPECTED_RULE["source"]
    execution["status"] = EXPECTED_RULE["status"]
    versions = dict(rule["versions"])
    versions["name"] = EXPECTED_RULE["versions"]["name"]
    execution["versions"] = versions
    return _same_shape(execution, EXPECTED_RULE)


def translate(rule_path: Path, output: Path, upstream_root: Path | None = None) -> Path:
    data = rule_path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    try:
        if any(isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)) for token in yaml.scan(data)):
            raise ValueError("YAML anchors and aliases are not accepted")
        rule = _normalize_yaml_keys(yaml.load(data, Loader=UniqueLoader))
    except (yaml.YAMLError, TypeError) as exc:
        raise ValueError(f"invalid YAML: {exc}") from exc
    if not _is_profile(rule):
        components = _components(rule)
        unsupported = [entry for entry in components if not entry["supported"]]
        known = {"family", "title", "source", "status", "calendar", "holding", "features", "direction",
                 "entry", "stop", "exits", "versions"}
        unknown = sorted(set(rule) - known, key=str) if isinstance(rule, dict) else ["<non-object root>"]
        raise ValueError("rule is outside the reviewed canonical profile; unknown root keys="
                         + json.dumps(unknown, ensure_ascii=False) + "; component mismatches="
                         + json.dumps(_shape_differences(rule, EXPECTED_RULE), ensure_ascii=False, default=str)
                         + "; unsupported/unknown components=" + json.dumps(unsupported, ensure_ascii=False, default=str))
    if upstream_root is not None:
        upstream_root = upstream_root.resolve()
        observed = {path: sha256(upstream_root / path) for path in UPSTREAM_HASHES}
        if observed != UPSTREAM_HASHES:
            raise ValueError("supplied upstream root does not match the reviewed source fingerprints")
    if output.name != "fx_next_h1_sma":
        raise ValueError("output directory basename must be fx_next_h1_sma to match the rulesheet code")
    if output.exists():
        raise FileExistsError(f"refusing to overwrite existing output: {output}")
    parent = output.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=parent))
    try:
        (staging / "來源").mkdir()
        code = STRATEGY.replace('title = "fx-next 黃金合成樣本 H1 SMA"', f"title = {rule['title']!r}")
        sheet = RULESHEET.replace("# fx-next 黃金合成樣本 H1 SMA", f"# {rule['title']}")
        sheet = sheet.replace("| 名稱 | fx-next 黃金合成樣本 H1 SMA |", f"| 名稱 | {rule['title']} |")
        (staging / "strategy.py").write_text(code, encoding="utf-8")
        (staging / "規則單.md").write_text(sheet, encoding="utf-8")
        (staging / "來源" / "original_rule.yaml").write_bytes(data)
        dependencies = ["src/fx/indicators.py", "src/fx/backtest/strategy.py", "src/fx/backtest/engine.py",
                        "src/fx/backtest/gate.py", "src/fx/backtest/costs.py", "src/fx/data/resample.py",
                        "src/fx/external/fx_next_costs.py", "src/fx/external/fx_next_fill.py",
                        "src/fx/stratgen/lint.py", "src/fx/stratgen/verify.py", "config/settings.yaml",
                        "config/symbols.yaml"]
        (staging / "evidence.json").write_text(json.dumps({
            "draft": True, "production_strategy": False, "profile_id": PROFILE_ID,
            "backend": "fx-next", "local_engine_compatible": False,
            "source_rule_sha256": digest, "source_rule_path": str(rule_path.resolve()),
            "reviewed_fixture_raw_rule_sha256": EXPECTED_RULE_SHA256,
            "canonical_rule_sha256": hashlib.sha256(json.dumps(rule, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
            "upstream_revision": "d99fd476a0365476f98c7979bb5faf2e268ac704",
            "upstream_dependency_fingerprints_verified_at_translation": upstream_root is not None,
            "upstream_identity": {"family": rule["family"], "title": rule["title"], "source": rule["source"],
                                  "status": rule["status"], "versions": rule["versions"]},
            "source_components": _components(rule),
            "component_mapping": {
                "bars.H1": "ctx.bars('H1', n), local high-timeframe bars derived from M1 Bid/Ask OHLC",
                "indicator.sma": "fx.indicators.sma over Bid close; raw values compared without price rounding",
                "expression.crossed_above/below": "a > b and prior a <= b; inverse for below, raw comparisons",
                "indicator.atr": "simple mean of latest true ranges from Bid H1 OHLC, length 14",
                "entry.close_confirm": "signal on H1 close, instruction executes at next available M1 open",
            "stop.atr_multiple and exit.target_r": "Bid H1 ATR produces price-unit stop/target distances; RelativeOpen distance fields anchor levels to actual entry fill on the fx-next compatible backend",
                "calendar": "NY 17:00 trading-day labels; weekend-named days skipped for entry",
                "holding": "expiry at third following tradable-day NY 17:00 boundary; weekend hold",
            },
            "local_semantic_gaps": [
                "local levels are fill-anchored but not tick-rounded; source rounding and cost behavior are unverified and may differ",
                "local strategy callbacks are H1 closes; max-days exit occurs at the first H1 callback at/after NY boundary, while upstream schedules exact boundary exit",
            ],
            "unresolved_external_components": [],
            "local_dependencies": {path: sha256(ROOT / path) for path in dependencies},
            "upstream_source_sha256": {
                path: digest for path, digest in UPSTREAM_HASHES.items()
            },
            "known_gaps": ["local cost model may differ from upstream; local stop/target levels are not tick-rounded and source rounding is unverified; no full result parity claim", "local max-days exit resolves at an H1 decision close, upstream at exact NY 17:00 boundary", "synthetic golden profile only; no production strategy claim"],
            "resolved_open_questions": ["Q1"],
            "unresolved_open_questions_block_freeze": ["Q2"],
            "verification_context": {
                "formal_verify": "Uses the recorded verify interval and local config defaults: data spread, 0 slippage, no spread floor or commission.",
                "benchmark_comparison": "The companion benchmark explicitly uses a 2.0-pip spread floor and 0.2-pip slippage; trade counts/results are not directly comparable to default verify.",
            }
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(staging, output)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return output
