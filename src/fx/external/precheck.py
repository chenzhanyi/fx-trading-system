"""Structural and semantic precheck for engine_rule_v1 rules."""
from __future__ import annotations

import math
import re
from datetime import datetime

from .capabilities import capability_catalog
from fx.backtest.costs import validate_cost_value

_TF = re.compile(r"^(?:M\d+|H\d+|D\d+|W\d+)$")
_SYMBOL = re.compile(r"^[A-Z0-9._-]{3,24}$")
_EXIT_TYPES = {"price", "fixed_pips", "atr", "trailing", "time"}
_EXOTIC_ENTRIES = {"stop_limit", "market_if_touched", "market_on_close"}


def precheck_rule(rule: dict) -> dict:
    items, mapping = [], {}

    def add(path, target=None, cls="需裁定", code=None, message="需人工確認"):
        item = {"field": path, "local_field": target, "classification": cls, "code": code, "message": message}
        items.append(item)
        if target and cls == "等價": mapping[path] = target
        elif target and cls == "需裁定": mapping[path] = target

    def obj(parent, key, required=False):
        if key not in parent:
            if required: add(key, code="RULE_INVALID", message="缺少必要字段")
            return None
        value = parent[key]
        if not isinstance(value, dict):
            add(key, code="RULE_INVALID", message="應為物件")
            return None
        return value

    def number(path, value, positive=False):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            add(path, code="RULE_INVALID", message="應為數值")
            return None
        try:
            valid = math.isfinite(value) and (not positive or value > 0)
        except (OverflowError, TypeError):
            valid = False
        if not valid:
            add(path, code="RULE_INVALID", message="數值必須有限且為正數" if positive else "數值必須有限")
            return None
        return float(value)

    def unknown_fields(path, value, known):
        for key in value.keys() - set(known):
            add(f"{path}.{key}", cls="不支援", code="RULE_ENGINE_GAP", message="字段未在本地規則映射中")

    if not isinstance(rule, dict):
        add("$", code="RULE_INVALID", message="規則必須為物件")
        return _report(items, mapping)
    if rule.get("schema") != "engine_rule_v1":
        add("schema", code="RULE_INVALID", message="schema 必須是 engine_rule_v1")
    allowed = {"schema", "strategy", "market", "entry", "exit", "risk", "execution", "signal", "same_bar", "indicators"}
    for key in rule.keys() - allowed:
        add(str(key), cls="不支援", code="RULE_ENGINE_GAP", message="外部字段不在規則契約中")

    market = obj(rule, "market", True) or {}
    unknown_fields("market", market, {"symbol", "timeframe"})
    catalog = capability_catalog()
    symbol = market.get("symbol")
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        add("market.symbol", code="RULE_INVALID", message="品種格式無效")
    elif symbol in catalog["instruments"]:
        add("market.symbol", "symbol", "等價", None, "本地品種")
    else:
        add("market.symbol", "symbol", "需裁定", "RULE_ENGINE_GAP", "格式合法，但本地沒有此品種")
    tf = market.get("timeframe")
    if not isinstance(tf, str) or not _TF.fullmatch(tf):
        add("market.timeframe", code="RULE_INVALID", message="週期格式無效")
    elif tf in catalog["timeframes"]:
        add("market.timeframe", "timeframe", "等價", None, "本地支持週期")
    else:
        add("market.timeframe", "timeframe", "需裁定", "RULE_ENGINE_GAP", "週期格式合法，但本地引擎不支持")

    entry = obj(rule, "entry", True) or {}
    unknown_fields("entry", entry, {"type", "direction", "price", "expire_at", "expire_bars", "size_factor", "signal", "reference_price", "fill_semantics"})
    etype, direction = entry.get("type"), entry.get("direction")
    if etype in ("market", "limit", "stop"):
        if etype == "market":
            add("entry.type", "Open", "等價", None, "市價指令在信號後首根 M1 開盤成交")
        elif entry.get("fill_semantics") == "engine_native":
            add("entry.type", "PlaceOrder", "等價", None, "已明確接受本地掛單同根語義")
        else:
            nuance = ("掛單開盤成交時同根掃止損與止盈；中途成交時同根只掃止損，止盈從下一根 M1 起" if etype == "limit"
                      else "突破單開盤成交可同根掃止損與止盈；中途成交同根只掃止損，止盈從下一根 M1 起")
            add("entry.type", "PlaceOrder", "需裁定", None, f"掛單成交時序需確認：{nuance}。設 fill_semantics=engine_native 可明確接受")
    elif isinstance(etype, str) and etype in _EXOTIC_ENTRIES:
        add("entry.type", "entry_type", "需裁定", "RULE_ENGINE_GAP", "合法入場類型，但本地沒有對應指令")
    else:
        add("entry.type", code="RULE_INVALID", message="必須是 market、limit 或 stop")
    if not isinstance(direction, str) or direction not in ("long", "short"):
        add("entry.direction", code="RULE_INVALID", message="必須是 long 或 short")
    else: add("entry.direction", "direction", "等價", None, "方向")
    if "signal" in entry:
        if isinstance(entry["signal"], str): add("entry.signal", "strategy_logic", "需裁定", None, "信號文字需審核後實作")
        else: add("entry.signal", code="RULE_INVALID", message="應為文字")
    if "size_factor" in entry:
        sf = number("entry.size_factor", entry["size_factor"], positive=True)
        if sf is not None and sf <= 1: add("entry.size_factor", "Open.size_factor/PlaceOrder.size_factor", "等價", None, "開倉倉位比例")
        elif sf is not None: add("entry.size_factor", code="RULE_INVALID", message="size_factor 不得大於 1")
    entry_price = None
    if etype in ("limit", "stop"):
        if "price" not in entry: add("entry.price", code="RULE_INVALID", message="掛單必須提供價格")
        else:
            entry_price = number("entry.price", entry["price"], positive=True)
            if entry_price is not None: add("entry.price", "PlaceOrder.price", "等價", None, "掛單觸發價格")
        for k in ("expire_at", "expire_bars"):
            if k in entry:
                if k == "expire_bars":
                    v = entry[k]
                    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                        add(f"entry.{k}", code="RULE_INVALID", message="必須是正整數")
                    else: add(f"entry.{k}", f"PlaceOrder.{k}", "等價", None, "掛單到期")
                elif not isinstance(entry[k], str) or not entry[k].strip():
                    add(f"entry.{k}", code="RULE_INVALID", message="必須是非空時間字串")
                else:
                    try: expiry = datetime.fromisoformat(entry[k].replace("Z", "+00:00"))
                    except ValueError: expiry = None
                    if expiry is None: add(f"entry.{k}", code="RULE_INVALID", message="必須是 ISO-8601 時間")
                    elif expiry.tzinfo is None: add(f"entry.{k}", "PlaceOrder.expire_at", "需裁定", None, "時間有效但未含時區，需裁定時區")
                    else: add(f"entry.{k}", "PlaceOrder.expire_at", "等價", None, "帶時區的到期時間")
        if entry.get("fill_semantics") not in (None, "engine_native"):
            add("entry.fill_semantics", code="RULE_INVALID", message="只接受 engine_native")
        elif "fill_semantics" in entry:
            add("entry.fill_semantics", "engine.pending_same_bar", "等價", None, "已確認採用本地掛單同根成交語義")
    elif "reference_price" in entry:
        entry_price = number("entry.reference_price", entry["reference_price"], positive=True)
        if entry_price is not None: add("entry.reference_price", None, "需裁定", None, "僅用於檢查止損/止盈方向，不是入場價格")
    if etype == "market" and "price" in entry:
        add("entry.price", code="RULE_INVALID", message="市價入場不接受預設成交價格；成交價由引擎按 M1 開盤決定")

    exit_obj = obj(rule, "exit", True) or {}
    unknown_fields("exit", exit_obj, {"stop", "target", "partial"})
    parsed_prices = {}
    for side in ("stop", "target"):
        if side not in exit_obj:
            if side == "stop": add("exit.stop", code="RULE_INVALID", message="引擎要求每次開倉必須提供止損")
            continue
        spec = exit_obj[side]
        if not isinstance(spec, dict):
            add(f"exit.{side}", code="RULE_INVALID", message="應為物件")
            continue
        unknown_fields(f"exit.{side}", spec, {"type", "value", "method", "period", "multiplier"})
        typ = spec.get("type")
        if not isinstance(typ, str) or typ not in _EXIT_TYPES:
            add(f"exit.{side}.type", code="RULE_INVALID", message="未知出場類型")
            continue
        if typ == "price":
            v = number(f"exit.{side}.value", spec.get("value"), positive=True)
            parsed_prices[side] = v
            if v is not None:
                action = "Open" if etype == "market" else "PlaceOrder"
                add(f"exit.{side}.value", f"{action}.{side}", "等價", None, "引擎接受具體止損/止盈價格")
        elif typ in ("fixed_pips", "atr", "trailing", "time"):
            target = "Modify.stop" if side == "stop" else "Close"
            add(f"exit.{side}", target, "需裁定", "RULE_ENGINE_GAP",
                "引擎有相應原語；計算/觸發算法需策略明確實作" if typ != "time" else "可用策略在指定時點市價平倉，需明確觸發規則")
            if "value" in spec and typ in ("fixed_pips", "atr"):
                number(f"exit.{side}.value", spec["value"], positive=True)
    if exit_obj.get("partial") is not None:
        partial = exit_obj["partial"]
        if not isinstance(partial, dict): add("exit.partial", code="RULE_INVALID", message="應為物件")
        else:
            unknown_fields("exit.partial", partial, {"fraction", "trigger", "condition"})
            frac = number("exit.partial.fraction", partial.get("fraction"), positive=True)
            if frac is not None and frac > 1: add("exit.partial.fraction", code="RULE_INVALID", message="比例不得大於 1")
            elif frac is not None: add("exit.partial", "Close.fraction", "需裁定", None, "引擎支持分批平倉；觸發條件仍需策略明確定義")
    if isinstance(direction, str) and direction in ("long", "short") and entry_price is not None:
        for side, price in parsed_prices.items():
            should_be_below = (side == "stop") == (direction == "long")
            if price is not None and (price < entry_price if should_be_below else price > entry_price) is False:
                bad_path = f"exit.{side}.value"
                items[:] = [i for i in items if not (i["field"] == bad_path and i["classification"] == "等價")]
                mapping.pop(bad_path, None)
                add(f"exit.{side}", code="RULE_INVALID", message="止損/止盈必須在入場價正確一側")

    # A market entry has no known price at precheck time. When both exits are
    # concrete prices, their relative ordering is still knowable and must be
    # valid regardless of the eventual fill price.
    if (etype == "market" and "reference_price" not in entry
            and isinstance(direction, str) and direction in ("long", "short")
            and parsed_prices.get("stop") is not None
            and parsed_prices.get("target") is not None):
        stop, target = parsed_prices["stop"], parsed_prices["target"]
        wrong_order = stop >= target if direction == "long" else stop <= target
        if wrong_order:
            for side in ("stop", "target"):
                path = f"exit.{side}.value"
                items[:] = [i for i in items if not (i["field"] == path and i["classification"] == "等價")]
                mapping.pop(path, None)
            expected = "止損必須低於止盈" if direction == "long" else "止損必須高於止盈"
            add("exit", code="RULE_INVALID", message=f"市價入場未提供參考價時，{expected}")

    if "strategy" in rule:
        strategy = rule["strategy"]
        if not isinstance(strategy, (str, dict)):
            add("strategy", code="RULE_INVALID", message="策略說明應為文字或物件")
        else:
            add("strategy", "strategy", "需裁定", None, "本地引擎允許自定義策略；代碼與信號邏輯需審核")
    if "signal" in rule:
        if not isinstance(rule["signal"], str): add("signal", code="RULE_INVALID", message="signal 應為文字")
        else: add("signal", "strategy_logic", "需裁定", None, "信號文字只作策略規格，須審核後實作")
    if "indicators" in rule:
        declared = rule["indicators"]
        if not isinstance(declared, list): add("indicators", code="RULE_INVALID", message="應為函數名稱列表")
        else:
            for idx, name in enumerate(declared):
                path = f"indicators.{idx}"
                if not isinstance(name, str): add(path, code="RULE_INVALID", message="指標名稱應為文字")
                elif name in catalog["indicators"]: add(path, f"fx.indicators.{name}", "需裁定", None, "本地指標函數可用；參數和策略引用需審核")
                elif re.fullmatch(r"[a-z][a-z0-9_]*", name): add(path, None, "不支援", "RULE_ENGINE_GAP", "本地指標庫沒有此函數")
                else: add(path, code="RULE_INVALID", message="指標名稱格式無效")
    if "risk" in rule:
        risk = obj(rule, "risk") or {}
        unknown_fields("risk", risk, {"sizing"})
        if "sizing" in risk:
            sizing = risk["sizing"]
            if not isinstance(sizing, dict): add("risk.sizing", code="RULE_INVALID", message="應為物件")
            elif sizing.get("mode") == "fixed":
                unknown_fields("risk.sizing", sizing, {"mode", "lots"})
                v = number("risk.sizing.lots", sizing.get("lots"), positive=True)
                if v is not None: add("risk.sizing.lots", "Sizing.lots", "等價", None, "固定手數")
            elif sizing.get("mode") == "risk":
                unknown_fields("risk.sizing", sizing, {"mode", "risk_pct"})
                v = number("risk.sizing.risk_pct", sizing.get("risk_pct"), positive=True)
                if v is not None: add("risk.sizing.risk_pct", "Sizing.risk_pct", "等價", None, "按風險百分比計算")
            else: add("risk.sizing.mode", code="RULE_INVALID", message="必須是 fixed 或 risk")
    if "execution" in rule:
        execution = obj(rule, "execution") or {}
        cost_values = {}
        nullable_costs = {"spread_pips", "spread_floor_pips"}
        for key, value in execution.items():
            if key == "cost_model":
                if not isinstance(value, str): add("execution.cost_model", code="RULE_INVALID", message="成本模型名稱必須是文字")
                elif value in catalog["costs"]["modes"]: add("execution.cost_model", "CostModel.mode", "等價", None, "成本方式")
                elif re.fullmatch(r"[a-z][a-z0-9_]*", value): add("execution.cost_model", None, "不支援", "RULE_ENGINE_GAP", "本地沒有此成本模型")
                else: add("execution.cost_model", code="RULE_INVALID", message="成本模型名稱格式無效")
            elif key in ("spread_pips", "slippage_pips", "commission_usd_per_lot", "trade_through_pips", "spread_floor_pips"):
                if value is None and key in nullable_costs:
                    parsed = None
                    cost_values[key] = parsed
                    add(f"execution.{key}", f"CostModel.{key}", "等價", None, "引擎成本參數")
                else:
                    try:
                        validate_cost_value(value, key)
                        parsed = float(value)
                    except (TypeError, ValueError, OverflowError):
                        add(f"execution.{key}", code="RULE_INVALID", message="成本值必須是有限非負數")
                        parsed = None
                    if parsed is not None:
                        cost_values[key] = parsed
                        add(f"execution.{key}", f"CostModel.{key}", "等價", None, "引擎成本參數")
            elif key == "same_bar":
                if value in ("stop_first", "stop_wins"):
                    add("execution.same_bar", "engine_same_bar", "等價", None, "引擎同根止損優先")
                elif value in ("target_first", "take_profit_first"):
                    add("execution.same_bar", None, "需裁定", "RULE_ENGINE_GAP", "引擎同根固定止損優先，目標優先無法由策略改寫；需用戶重裁規則")
                else: add("execution.same_bar", code="RULE_INVALID", message="未識別的同根出場規則")
            else: add(f"execution.{key}", code="RULE_ENGINE_GAP", cls="不支援", message="未知成本字段")
        if execution.get("cost_model") == "fixed":
            if cost_values.get("spread_pips") is None:
                items[:] = [i for i in items if i["field"] != "execution.spread_pips"]
                mapping.pop("execution.spread_pips", None)
                add("execution.spread_pips", code="RULE_INVALID", message="fixed 成本模型必須提供 spread_pips")
            if cost_values.get("spread_floor_pips") is not None:
                items[:] = [i for i in items if i["field"] != "execution.spread_floor_pips"]
                mapping.pop("execution.spread_floor_pips", None)
                add("execution.spread_floor_pips", code="RULE_INVALID", message="fixed 成本模型不可設定 spread_floor_pips")
    if "same_bar" in rule:
        value = rule["same_bar"]
        if value in ("stop_first", "stop_wins"):
            add("same_bar", "engine_same_bar", "等價", None, "引擎同根止損優先")
        elif value in ("target_first", "take_profit_first"):
            add("same_bar", None, "需裁定", "RULE_ENGINE_GAP", "引擎同根固定止損優先，目標優先無法由策略改寫；需用戶重裁規則")
        else: add("same_bar", code="RULE_INVALID", message="未識別的同根出場規則")
    return _report(items, mapping)


def _report(items, mapping):
    return {"schema": "rule_precheck_v1", "items": items, "field_mapping": mapping,
            "rule_invalid": [x for x in items if x["code"] == "RULE_INVALID"],
            "engine_gaps": [x for x in items if x["code"] == "RULE_ENGINE_GAP"]}


def render_rule_draft(rule: dict, report: dict) -> str:
    """Render a draft in the existing 規則單.md section shape; external text is escaped."""
    from fx.stratgen.sheet import SECTIONS, RULE_SECTIONS, INFO_KEYS

    def safe(value):
        return str(value).replace("\\", "\\\\").replace("`", "\\`").replace("|", "\\|").replace("\n", "\\n").replace("\r", "\\r")

    def destination(path):
        base = path.split(".")[0]
        if path.startswith("exit.stop"): return "止損"
        if path.startswith(("exit.target", "exit.partial")): return "止盈與出場"
        if path.startswith("risk."): return "倉位"
        if base in ("strategy", "signal", "execution", "indicators", "same_bar"): return "定義"
        if base in ("entry", "market"): return "入場"
        return None

    items = report.get("items", [])
    relevant = {destination(i["field"]) for i in items} - {None}
    if any(i["classification"] != "等價" for i in items): relevant.add("未決問題")
    lines = ["# 外部規則草稿", "", "## 基本信息", "", "| 項目 | 內容 |", "|---|---|"]
    info = {"品種": rule.get("market", {}).get("symbol", "待裁定") if isinstance(rule.get("market"), dict) else "待裁定",
            "判定週期": rule.get("market", {}).get("timeframe", "待裁定") if isinstance(rule.get("market"), dict) else "待裁定",
            "狀態": "草稿"}
    for key in INFO_KEYS:
        value = info.get(key, "待裁定")
        lines.append(f"| {safe(key)} | {safe(value)} |")
    lines.append("")
    counters = {"定義": 0, "入場": 0, "過濾": 0, "止損": 0, "止盈與出場": 0, "倉位": 0}
    for section in SECTIONS:
        if section == "基本信息" or (section != "來源" and section not in relevant): continue
        lines.extend([f"## {section}", ""])
        if section == "來源": lines.append("- **原文**〔AI補完〕 外部規則匯入；原始內容由收件記錄保存。")
        elif section in RULE_SECTIONS:
            for item in items:
                path = item["field"]
                if destination(path) != section: continue
                value = rule
                try:
                    for part in path.split("."):
                        if isinstance(value, list): value = value[int(part)]
                        else: value = value[part]
                except (KeyError, TypeError, IndexError, ValueError): value = item["message"]
                counters[section] += 1
                prefix = RULE_SECTIONS[section]
                target = item.get("local_field") or report.get("field_mapping", {}).get(path) or "待裁定"
                cls = item["classification"]
                source = "原文" if cls == "等價" else "AI補完"
                lines.append(f"- **{prefix}{counters[section]}**〔{source}〕 `{safe(path)}` → `{safe(target)}`：`{safe(value)}`；{safe(item['message'])}")
            if section == "止損" and not any(x.startswith("- **S") for x in lines[-10:]):
                lines.append("- **S1**〔AI補完〕 初始止損依外部規則待裁定，開倉時必須能計算具體價格。")
            exit_for_draft = rule.get("exit") if isinstance(rule.get("exit"), dict) else {}
            if section == "止盈與出場" and "partial" in exit_for_draft:
                lines.append(f"- **X{counters[section]+1}**〔AI補完〕 分批出場條件待審核：`{safe(exit_for_draft['partial'])}`")
        elif section == "未決問題":
            qn = 0
            for item in items:
                if item["classification"] != "等價":
                    qn += 1
                    lines.append(f"- **Q{qn}**〔必答〕 `{safe(item['field'])}`：{safe(item['message'])}")
                    lines.append("  - 原話：外部規則字段")
                    lines.append("  - 現狀：本稿仍為草稿，未經用戶裁定")
                    lines.append("  - 選項：(a) 按本地引擎語義實作；(b) 修改外部規則")
        else: lines.append("無")
        lines.append("")
    return "\n".join(lines)
