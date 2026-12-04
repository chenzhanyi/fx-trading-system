"""只供策略校驗與抽查使用的基礎倉位契約。策略自身的開倉比例仍由引擎套用。"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from .sheet import SHEET_NAME, Sheet, parse, table_rows

if TYPE_CHECKING:
    from ..backtest.costs import Sizing

FIELD = "校驗基礎倉位"
DEFAULT = "平台預設"
_DECIMAL = r"[0-9]+(?:\.[0-9]+)?"
_DECLARED = re.compile(rf"(risk_pct|fixed_lots)=({_DECIMAL})")
_FORMAT = f"請在基本信息的「{FIELD}」填單一值：{DEFAULT}、risk_pct=2 或 fixed_lots=0.10"

# 歷史規則單只認 P 規則中實際指定的數值/參數。帳戶的風險限額、信號倍率、
# 示範數字及作者提供的區間均不是一次校驗的選值。
_NON_SETTING = re.compile(
    r"上限|下限|限額|(?:最高|最低|最多|最少|至多|至少|不超過|不得超過|不高於|不低於|不得高於|不大於)"
    r"|以內|以下|以上|封頂|[<>≤≥]|槓桿|策略內部|策略內的|建議|舉例|示例|範例|例如|可選|假設|範圍|[擇择]一|[二兩两多]選一|任選"
    r"|未(?:給|要求|指定|規定)|不(?:指定|設定|採用|要求)"
    r"|(?:%|％|手|[0-9])\s*(?:至|到|或|[~～–—-])\s*(?:[0-9]|`)"
)
_REF = r"`[a-zA-Z_][a-zA-Z_0-9]*`"
_TOKEN = rf"(?:{_REF}|[+\-]?(?:[0-9]+(?:\.[0-9]+)?(?:[eE][+\-]?[0-9]+)?|\.[0-9]+|nan|inf(?:inity)?|∞))"
_RISK = r"(?:(?:每筆|單筆)(?:交易的?|基礎|初始|止損|權益|帳戶|賬戶)*風險|基礎風險)"
_ACCOUNT = r"(?:(?:開倉時|當前|當時|目前)?(?:帳戶|賬戶)?(?:權益|資本|資金|淨值|餘額))"
_VALUE = r"\s*(?:佔|占|為|是|設為|設定為|取|[=：:])?\s*"
_RISK_VALUE = re.compile(
    rf"{_RISK}(?P<pct>百分比|比例)?{_VALUE}(?:{_ACCOUNT}的?\s*)?(?P<value>{_TOKEN})\s*(?P<unit>[%％倍])?",
    re.I)
_FIXED_VALUE = re.compile(
    rf"固定(?:基礎)?手數{_VALUE}(?P<count>{_TOKEN})(?:\s*手)?"
    rf"|(?:固定(?:為|使用|取)?|基礎倉位(?:設為|設定為|為))\s*(?P<lots>{_TOKEN})\s*手", re.I)
_PARAM_SETTING = re.compile(rf"(?:以|用|按)\s*(?P<param>{_REF})\s*(?:設定|設置|指定)基礎(?:倉位|風險)")
_RATIO_UNIT = re.compile(r"小數比例|以小數表示|(?:1\s*(?:代表|等於|表示|=)\s*100|0\.01\s*(?:代表|等於|表示|=)\s*1)\s*[%％]")
_PERCENT_UNIT = re.compile(r"百分比|百分數|單位(?:為|是)?\s*[%％]")
_OTHER_AMOUNT = re.compile(
    r"上限|下限|限額|槓桿|缺口|倉位縮放|(?:開倉|信號|訊號)(?:所)?(?:使用|佔用|佔|占)的?(?:平台)?基礎倉位的?(?:比例|倍率)")


class SizingError(ValueError):
    def __init__(self, message: str, line: int = 0):
        super().__init__(message)
        self.line = line


@dataclass(frozen=True)
class BaseSizing:
    mode: str
    value: float
    source: str

    @property
    def label(self) -> str:
        return f"{'risk_pct' if self.mode == 'risk' else 'fixed_lots'}={str(self.value).removesuffix('.0')}"

    def as_record(self) -> dict:
        return {"mode": self.mode, "risk_pct" if self.mode == "risk" else "lots": self.value}


def _checked(mode: str, raw: str, source: str, line: int, *, multiplier: int = 1) -> BaseSizing:
    try:
        # Scale the written decimal before rounding once to the engine's float.
        value = float(Decimal(raw) * multiplier) if multiplier != 1 else float(raw)
    except (TypeError, ValueError, ArithmeticError):
        value = math.nan
    if not math.isfinite(value) or value <= 0 or (mode == "risk" and value > 100):
        unit = "大於 0 且至多 100 的百分數" if mode == "risk" else "大於 0 的有限手數"
        raise SizingError(f"{source} 的{FIELD}「{raw}」無效，須為{unit}", line)
    return BaseSizing(mode, value, source)


def _legacy_settings(sheet: Sheet, declared: BaseSizing | None) -> Iterator[tuple[BaseSizing, int]]:
    params = sheet.param_map()
    for rule in sheet.active_rules:
        if rule.prefix != "P" or rule.section != "倉位":
            continue
        for clause in re.split(r"[。，,；;\n]", rule.full_text):
            if _NON_SETTING.search(clause):
                continue
            values = [(m["count"] or m["lots"], "fixed", "手") for m in _FIXED_VALUE.finditer(clause)]
            values.extend((m["value"], "risk", m["unit"] or m["pct"]) for m in _RISK_VALUE.finditer(clause))
            for match in _PARAM_SETTING.finditer(clause):
                param = params.get(match["param"].strip("`"))
                if param and re.search("風險|固定手數|固定手", param.meaning):
                    values.append((match["param"], "risk", None))
            for token, mode, unit in values:
                source = f"{rule.id}〔{rule.source}〕"
                if token.startswith("`"):
                    name = token.strip("`")
                    param = params.get(name)
                    if param is None:
                        raise SizingError(f"{source} 指定的基礎倉位參數 {name} 缺少預設值。{_FORMAT}", rule.line)
                    source += f"／{name}{param.source_raw}"
                    raw = param.default_raw
                    if _OTHER_AMOUNT.search(param.meaning):
                        raise SizingError(f"{source} 的含義為「{param.meaning}」，與指定為校驗基礎倉位的用法有歧義。請核實 P 規則", rule.line)
                    if unit in ("%", "％") and _RATIO_UNIT.search(param.meaning):
                        raise SizingError(f"{source} 的參數以小數比例表示，但規則又加了百分號。請統一單位", rule.line)
                    if unit in (None, "比例"):
                        if _RATIO_UNIT.search(param.meaning):
                            unit = "倍"
                        elif _PERCENT_UNIT.search(param.meaning):
                            unit = "%"
                        elif "固定手數" in param.meaning or "固定手" in param.meaning:
                            mode, unit = "fixed", "手"
                else:
                    raw = token
                if mode == "risk" and unit not in ("%", "％", "百分比", "倍"):
                    if declared and declared.mode == "risk":
                        # 單位缺失時，只允許明列欄位在兩個可能值之中消歧。
                        if any(_checked("fixed", raw, source, rule.line, multiplier=scale).value == declared.value
                               for scale in (1, 100)):
                            continue
                    raise SizingError(f"{source} 的每筆基礎風險 {token} 未說明是百分數或權益倍數。{_FORMAT}", rule.line)
                yield _checked(mode, raw, source, rule.line, multiplier=100 if unit == "倍" else 1), rule.line


def _check_fixed_lots(required: BaseSizing, symbol: str, spec: dict, line: int) -> None:
    from ..backtest.costs import floor_lots
    try:
        minimum = float(spec["min_lot"])
        step = float(spec["lot_step"])
        contract = float(spec["contract_size"])
    except (KeyError, ValueError, TypeError, OverflowError):
        minimum = step = contract = math.nan
    if not all(math.isfinite(v) and v > 0 for v in (minimum, step, contract)):
        raise SizingError(f"{symbol} 品種規格須有有效的 min_lot、lot_step、contract_size 才能校驗固定手數", line)
    lots = required.value
    prefix = f"{required.source} 指定 {symbol} 固定 {lots} 手"
    if math.ulp(lots) > step or not math.isfinite(lots / step) or not math.isfinite(lots * contract):
        raise SizingError(f"{prefix}，數值太大，無法依品種步長 {step} 手精確核算", line)
    rounded = floor_lots(lots, step)
    if rounded <= 0 or rounded < minimum - 1e-12:
        raise SizingError(f"{prefix}，按步長向下取整為 {rounded} 手，低於最小手數 {minimum}，請核實規則單", line)
    if not math.isclose(lots, rounded, rel_tol=0, abs_tol=step * 1e-9 + math.ulp(lots)):
        raise SizingError(f"{prefix}，不符合步長 {step} 手，引擎會向下取整為 {rounded} 手，請核實規則單", line)


def sheet_sizing(sheet: Sheet, *, spec: dict | None = None) -> BaseSizing | None:
    """解析單一選值。None 表示由本次平台回測設定提供；新舊寫法的明確矛盾交給 lint。"""
    info = sheet.section("基本信息")
    rows = [(n, cells) for n, cells in table_rows(info.body) if cells[0] == FIELD] if info else []
    declared = None
    source_line = 0
    if rows:
        line, cells = rows[0]
        if len(rows) != 1 or len(cells) != 2:
            raise SizingError(f"「{FIELD}」只能有一列、一個內容格。{_FORMAT}", rows[-1][0])
        if cells[1] != DEFAULT:
            match = _DECLARED.fullmatch(cells[1])
            if not match:
                raise SizingError(f"無效的{FIELD}「{cells[1]}」。{_FORMAT}", line)
            declared = _checked("risk" if match[1] == "risk_pct" else "fixed", match[2], f"基本信息「{FIELD}」", line)
            source_line = line
    field_source = declared.source if declared else None
    for legacy, line in _legacy_settings(sheet, declared):
        if not rows and declared is None:
            declared = legacy
            source_line = line
        elif declared is None or declared.as_record() != legacy.as_record():
            first = f"{declared.source} {declared.label}" if declared else DEFAULT
            raise SizingError(f"{FIELD}相互矛盾：{first} 與 {legacy.source} {legacy.label}。請統一規則單", line)
        elif field_source and declared.source == field_source:
            declared = BaseSizing(declared.mode, declared.value, f"{field_source}；{legacy.source}")
    if declared and declared.mode == "fixed" and (symbol := sheet.info_value("品種")):
        if spec is None:
            from ..data import config
            spec = config.symbols().get(symbol)
        if spec is not None:
            _check_fixed_lots(declared, symbol, spec, source_line)
    return declared


def effective_sizing(requirement: BaseSizing | None, bt: dict) -> Sizing:
    from ..backtest import Sizing
    mode, lots, risk = bt["sizing"], bt["lots"], bt["risk_pct"]
    if requirement is not None:
        mode = requirement.mode
        if mode == "risk":
            risk = requirement.value
        else:
            lots = requirement.value
    return Sizing(mode, lots=lots, risk_pct=risk)


def sizing_record(sizing: Sizing) -> dict:
    """收據只比較執行中的模式與值；另一模式的設定不會改變這次倉位。"""
    if sizing.mode == "risk":
        return {"mode": "risk", "risk_pct": sizing.risk_pct}
    return {"mode": "fixed", "lots": sizing.lots}


def sizing_description(active: dict) -> str:
    if active["mode"] == "risk":
        return f"每筆風險 {active['risk_pct']}%"
    return f"固定 {active['lots']} 手"


def verification_sizing_issue(code_dir: Path, verify_record: dict | None) -> str | None:
    """現行規則與校驗收據可否配用。舊收據無倉位欄時只承認沿用平台預設。"""
    path = Path(code_dir) / SHEET_NAME
    if not path.is_file():
        return None  # 尚無規則單的初步狀態，由原本的檔案/指紋檢查處理。
    try:
        required = sheet_sizing(parse(path))
    except SizingError as exc:
        return f"{exc}。請修正規則單再重新校驗（verify）"
    return receipt_sizing_issue(required, verify_record)


def receipt_sizing_issue(required: BaseSizing | None, verify_record: dict | None, *,
                         expected: dict | None = None) -> str | None:
    """使用已解析的同一份設定，供已完成 prepare 的抽查及流程入口共用。"""
    if verify_record is not None and not isinstance(verify_record, dict):
        return "校驗記錄格式無效。請重新校驗（verify）"
    if verify_record is None or "verification_sizing" not in verify_record:
        if required is None:
            return None
        return f"舊校驗記錄未記載{FIELD}，目前 {required.source} 指定 {required.label}。請重新校驗（verify）"
    actual = verify_record["verification_sizing"]
    if expected is None:
        if required is not None:
            expected = required.as_record()
        else:
            from ..data import config
            expected = sizing_record(effective_sizing(None, config.settings()["backtest"]))
    key = "risk_pct" if expected["mode"] == "risk" else "lots"
    if (not isinstance(actual, dict) or type(actual.get(key)) not in (float, int)
            or actual.get("mode") != expected["mode"] or actual[key] != expected[key]):
        return f"校驗記錄的{FIELD} {actual} 與目前設定 {expected} 不符。請重新校驗（verify）"
    return None
