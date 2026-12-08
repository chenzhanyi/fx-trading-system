"""Preregister a frozen class B parameter grid before reading any market data or results."""
from __future__ import annotations

import ast
import fcntl
import hashlib
import itertools
import json
import math
import os
import re
import subprocess
import tempfile
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from ..strategies.loader import StrategyLoadError, load_module
from ..stratgen.freeze import freeze_status, read_freeze
from ..stratgen.retune import RetuneRefused, read_defaults
from ..stratgen.sheet import (CODE_NAME, NUM_RE, SHEET_NAME, SOURCES, param_default, param_range,
                             parse, strip_source)
from . import tune_batch


class TuneRegistrationError(ValueError):
    """The frozen inputs cannot be registered with this grid."""


class TuneRegistrationStorageError(TuneRegistrationError):
    """Recheck the frozen files or Git on the next scan; changing the grid cannot fix this."""


_IDENTITY = ("version", "sheet_sha256", "code_sha256")
_SOURCE_ORDER = ("原文", "用戶裁定", "轉述", "AI補完")
_AXES = {"core", "non_core_scan", "constraints"}
_LIMIT = re.compile(r"參數(?:之間|間|的)?(?:約束|限制|關係)|取值限制|交叉限制|搭配限制|(?:約束|constraints?)\s*[：:]", re.I)
_QUALIFIER = re.compile(r"須|必須|不得|只能|限從|只允許|只接受|僅可|僅限|遞增|步長|相依|連動|聯動|配合|成對|互斥|成比例|同步|倍數關係|依賴")
_STEP_WORD = r"步長|步幅|步進|每次(?:增加|加|遞增)\s*(?=[\dA-Za-z_-])|(?:從|自)下限起按"
_DOMAIN_PROSE = re.compile(r"搭配|配合|相依|聯動|連動|成對|互斥|成比例|依賴|整數倍|不連續|合法組合|允許組合|" + _STEP_WORD)
_CATEGORY = re.compile(r"類別型|枚舉|列舉型|開關|模式(?:代碼|編號|切換)|(?:出場|入場)方式(?:代碼|切換)|\b(?:enum|categorical)\b", re.I)
_WORDS = (("不大於", "<="), ("不可大於", "<="), ("不得大於", "<="), ("不能大於", "<="),
          ("不小於", ">="), ("不可小於", ">="), ("不得小於", ">="), ("不能小於", ">="),
          ("小於等於", "<="), ("大於等於", ">="), ("低於", "<"), ("高於", ">"),
          ("小於", "<"), ("大於", ">"), ("等於", "=="),
          ("≤", "<="), ("≥", ">="), ("≠", "!="))


def _freeze(directory):
    if (not tune_batch.CODE_RE.fullmatch(directory.name) or directory.is_symlink()
            or any((directory / n).is_symlink() for n in (SHEET_NAME, CODE_NAME, "凍結.json"))):
        raise TuneRegistrationStorageError("策略目錄或凍結檔案路徑無效")
    status = freeze_status(directory)
    if (status["status"] != "frozen" or status.get("deps_changed") or type(status["version"]) is not int
            or status["version"] < 1):
        raise TuneRegistrationStorageError(f"請確認目前凍結版本與校驗證據（{status['label']}）")
    current = (read_freeze(directory) or {}).get("current") or {}
    if (current.get("screen_v2") or {}).get("classification") != "B":
        raise TuneRegistrationError("目前凍結版本缺少 B 類來源證據")
    return {k: status[k] for k in _IDENTITY}


def _parameters(directory, *, review=False):
    sheet = parse(directory / SHEET_NAME)
    source = (directory / CODE_NAME).read_text(encoding="utf-8")
    try:
        defaults = read_defaults(source)
    except (SyntaxError, RetuneRefused):
        if not review:
            raise
        defaults = {}
    names_match = (not sheet.bad_param_lines and len(sheet.params) == len(defaults)
                   and {p.name for p in sheet.params} == set(defaults))
    if not names_match and not review:
        raise TuneRegistrationError("規則單參數表與 strategy.py 的 DEFAULTS 名稱不一致或有重複")
    rows = []
    for p in sheet.params:
        value, bounds, declared = defaults.get(p.name), param_range(p), param_default(p)
        source_name = strip_source(p.source_raw)
        reason = ""
        if (declared is None or value != declared or type(value) not in (bool, int, float)
                or isinstance(declared, bool) != isinstance(value, bool) or not math.isfinite(value)):
            reason = f"{p.name} 的規則單預設值與 DEFAULTS 不一致"
        elif source_name not in SOURCES:
            reason = f"{p.name} 的範圍來源「{p.source_raw}」不明"
        elif not bounds or not bounds[0] <= value <= bounds[1]:
            reason = f"{p.name} 的允許範圍「{p.range_raw}」不明或未包含預設值"
        if reason and not review:
            raise TuneRegistrationError(reason)
        categorical = (type(value) is bool or bool(_CATEGORY.search(p.meaning)) or
                       len(re.findall(r"\b\d+\s*[=＝:：]\s*[A-Za-z\u3400-\u9fff]", p.meaning)) >= 2)
        rows.append({"name": p.name, "default": declared if review else value, "raw_default": p.default_raw, "range": p.range_raw,
                     "source": source_name or p.source_raw, "meaning": p.meaning,
                     "adjustable": bool(names_match and not reason and not categorical and bounds[0] != bounds[1]),
                     "is_int": type(value) is int, "min": bounds[0] if bounds else None,
                     "max": bounds[1] if bounds else None, "issue": reason})
    if review:
        for line, raw in sheet.bad_param_lines:
            name, default, bounds, meaning, origin = (raw.split("|") + [""] * 5)[:5]
            rows.append({"name": name, "default": default, "raw_default": default, "range": bounds,
                         "source": origin, "meaning": meaning, "adjustable": False, "is_int": False,
                         "min": None, "max": None, "raw": raw, "issue": f"第 {line} 行參數欄位格式不明"})
    return sheet, source, defaults, rows


def sheet_parameters(directory):
    """Parameter names, frozen defaults, bounds, source and meaning for the review form."""
    try:
        directory = Path(directory)
        _freeze(directory)
        return _parameters(directory, review=True)[-1]
    except (OSError, UnicodeError, TypeError, AttributeError) as exc:
        raise TuneRegistrationStorageError(str(exc)) from exc


def _grid(row):
    lo, hi, default = row["min"], row["max"], row["default"]
    if row["is_int"]:
        lo, hi = math.ceil(lo), math.floor(hi)
        mid = (lo + hi) // 2
    else:
        mid = float((Decimal(str(lo)) + Decimal(str(hi))) / 2)
    return sorted({lo, default if lo < default < hi else mid, hi})


def _comparison(text, defaults):
    """Accept only the comparisons supported by the existing manifest evaluator."""
    try:
        tree = ast.parse(text.strip(), mode="eval").body
        if not isinstance(tree, (ast.Compare, ast.BoolOp, ast.UnaryOp)):
            return None
        if not any(isinstance(node, ast.Compare) for node in ast.walk(tree)):
            return None
        expr = ast.unparse(tree)
        tune_batch.eval_constraint(expr, defaults)
        return expr
    except (SyntaxError, ValueError, ArithmeticError, tune_batch.TuneBatchError):
        return None


def _document_limits(sheet, rows, defaults):
    limits, unclear, discrete = [], [], {}
    adjustable = {r["name"] for r in rows if r["adjustable"]}
    lines = [(r["meaning"], r["name"], False) for r in rows if r["adjustable"]]
    for section in sheet.sections:
        if _LIMIT.search(section.name) or section.name.lower() in ("約束", "constraints"):
            lines.extend((s, None, True) for _, s in section.content())
        elif section.name != "參數表":
            for _, s in section.content():
                for fragment in re.split(r"[。，；;]", s):
                    if (marker := _LIMIT.search(fragment)):
                        lines.append((fragment[marker.end():].lstrip("：: "), None, True))
    # A comparison of a bar index, price or indicator is a market rule, not a parameter constraint.
    param = r"(?<![A-Za-z0-9_])(?:" + "|".join(map(re.escape, defaults)) + r")(?![A-Za-z0-9_])"
    operator = r"(?:[<>!=≤≥≠]+|小於等於|大於等於|小於|大於|不大於|不小於)"
    direct = re.compile(param + r"\s*(?:必須|須|應)?\s*" + operator + r"\s*" + param)
    named_ticks = re.compile(param + r"\s*(?:的)?\s*(?:" + _STEP_WORD + r"|只接受|僅限|只允許)")
    for rule in sheet.active_rules:
        for fragment in re.split(r"[。，；;]", rule.full_text):
            fragment = fragment.replace(chr(96), "").strip()
            if match := named_ticks.search(fragment):
                lines.append((fragment[match.start():], None, False))
            elif direct.search(fragment) or ("參數" in fragment and _DOMAIN_PROSE.search(fragment)):
                lines.append((re.sub(r"^(?:因為|要求|規定|參數)\s*", "", fragment), None, False))
    for line, subject, explicit in lines:
        text = line.replace(chr(96), "").strip().strip("-* ")
        for fragment in re.split(r"[。；;，]", text):
            clause = fragment.strip()
            if not clause:
                continue
            names = set(re.findall(r"[A-Za-z_]\w*", clause, re.ASCII)) & set(defaults)
            mentioned = names | ({subject} if subject else set())
            if not explicit and not names and not _QUALIFIER.search(clause) and not _DOMAIN_PROSE.search(clause):
                continue
            if explicit and re.fullmatch(r"(?:參數)?(?:約束|限制)?[：:\s]*(?:無|沒有|none)", clause, re.I):
                continue
            source_name = subject
            if not source_name and len(names & adjustable) == 1:
                source_name = next(iter(names & adjustable))
            if source_name and (domain := _numeric_domain(source_name, clause, defaults, rows)):
                expr, points = domain
                limits.append(expr)
                if points is not None:
                    prior = discrete.get(source_name)
                    discrete[source_name] = set(points) if prior is None else prior.intersection(points)
                continue
            norm = clause
            for word, op in _WORDS:
                norm = norm.replace(word, op)
            norm = re.sub(r"(?:必須|應該|應當|必需|需要|嚴格|須|應)", "", norm)
            norm = re.sub(r".*?(?:約束|參數限制|取值限制|constraint)[：:\s]*", "", norm, flags=re.I)
            norm = norm.strip(" ：:")
            if subject and re.match(r"^[<>=!]", norm):
                norm = f"{subject} {norm}"
            expr = _comparison(norm, defaults)
            if expr:
                limits.append(expr)
            elif (explicit or _DOMAIN_PROSE.search(clause)
                  or (subject and _QUALIFIER.search(clause) and (names or "只" in clause or "僅" in clause))):
                unclear.append((mentioned, clause))
            elif names & adjustable and len(names) >= 2 and re.search(r"\w\s*[<>=!]+\s*\w", norm, re.ASCII):
                unclear.append((mentioned, clause))
    return list(dict.fromkeys(limits)), unclear, discrete


def _numeric_domain(name, clause, defaults, rows):
    """Return a declared constraint and its finite ticks when the sheet specifies them."""
    row = next(r for r in rows if r["name"] == name)
    term = re.fullmatch(r".*?(?:只接受|僅限|只允許)(?:整數|數值)?\s*(.+)", clause)
    if term:
        choices = re.sub(r"[（(]含端點[）)]", "", term[1]).strip()
        expressions, points = [], set()
        for piece in re.split(r"、|或|,", choices):
            match = re.fullmatch(rf"\s*({NUM_RE})(?:\s*(?:至|到|–|~)\s*({NUM_RE}))?\s*", piece)
            if not match:
                return None
            expressions.append(f"{match[1]} <= {name} <= {match[2]}" if match[2] else f"{name} == {match[1]}")
            lo = Decimal(match[1])
            hi = Decimal(match[2] or match[1])
            if points is None:
                continue
            if hi == lo:
                points.add(lo)
            elif row["is_int"] and 0 < hi - lo <= tune_batch.MAX_CASES:
                points.update(range(math.ceil(lo), math.floor(hi) + 1))
            else:
                points = None
        return " or ".join(expressions), points
    token = rf"({NUM_RE}|[A-Za-z_]\w*)"
    step = re.fullmatch(rf".*?(?:從|自)下限起按\s*{token}\s*遞增(?:的值)?", clause)
    if not step:
        step = re.search(rf"(?:^|、)(?:{re.escape(name)}\s*(?:的)?\s*)?(?:步長|步幅|步進|每次(?:增加|加|遞增))\s*(?:為|是|[：:=])?\s*{token}$", clause)
    if step:
        if re.fullmatch(NUM_RE, step[1]):
            delta = Decimal(step[1])
        else:
            step_row = next((r for r in rows if r["name"] == step[1]), None)
            if (not step_row or step_row["min"] != step_row["max"]
                    or type(defaults[step[1]]) not in (int, float)):
                return None
            delta = Decimal(str(defaults[step[1]]))
        if delta <= 0 or (row["is_int"] and delta != delta.to_integral_value()):
            return None
        lo, hi = (Decimal(str(row[k])) for k in ("min", "max"))
        steps = (Fraction(hi) - Fraction(lo)) / Fraction(delta)
        if steps.denominator != 1 or steps <= 0:
            return None
        count = int(steps)
        if count <= 128:
            points = [lo + i * delta for i in range(int(count) + 1)]
            return " or ".join(f"{name} == {v:f}" for v in points), points
        # A large grid only needs the declared coarse samples; keep the exact tick test for manual overrides.
        default = Decimal(str(defaults[name]))
        middle = default if lo < default < hi else lo + (count // 2) * delta
        return f"{lo:f} <= {name} <= {hi:f} and on_step({name}, {lo:f}, {delta:f})", [lo, middle, hi]
    return None


def _lookup_name(node, defaults):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1:
        if node.func.id in ("int", "float"):
            name = _lookup_name(node.args[0], defaults)
            if name and (node.func.id == "float" or type(defaults[name]) is int):
                return name
    if isinstance(node, ast.Subscript):
        mapping, key = node.value, node.slice
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "get" and node.args):
        mapping, key = node.func.value, node.args[0]
    else:
        return None
    if (isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value in defaults
            and not (isinstance(mapping, ast.Name) and mapping.id.isupper())):
        return key.value
    return None


def _python_limits(source, defaults):
    """Read explicit cross-parameter rejection guards. Validate every actual constructor separately."""
    limits, unclear = [], []
    module = ast.parse(source)
    strategy = next((c for c in module.body if isinstance(c, ast.ClassDef) and c.name == "Strategy"), None)
    functions = {f.name: f for f in module.body if isinstance(f, ast.FunctionDef)}
    methods = {f.name: f for f in strategy.body if isinstance(f, ast.FunctionDef)} if strategy else {}
    pending = [methods["__init__"]] if "__init__" in methods else []
    checks, visited = [], set()
    while pending:
        fn = pending.pop()
        if fn in visited:
            continue
        visited.add(fn)
        aliases = {}
        for assign in (n for n in ast.walk(fn) if isinstance(n, ast.Assign)):
            name = _lookup_name(assign.value, defaults)
            for target in assign.targets:
                alias = ast.unparse(target)
                if alias in aliases and aliases[alias] != name:
                    aliases[alias] = None
                else:
                    aliases[alias] = name
        for expr in ast.walk(fn):
            if isinstance(expr, ast.If):
                checks.append((expr, aliases))
            elif isinstance(expr, ast.Call):
                callee = expr.func
                if isinstance(callee, ast.Name) and callee.id in functions:
                    pending.append(functions[callee.id])
                elif (isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name)
                      and callee.value.id == "self" and callee.attr in methods):
                    pending.append(methods[callee.attr])
    for node, aliases in checks:
        if not any(isinstance(s, ast.Raise) for s in node.body):
            continue
        guard = ast.unparse(node.test)
        for expr in ast.walk(node.test):
            name = _lookup_name(expr, defaults) or aliases.get(ast.unparse(expr))
            if name:
                guard = re.sub(r"(?<![\w.])" + re.escape(ast.unparse(expr)) + r"(?!\w)", name, guard)
        guard = re.sub(r"\bDEFAULTS\[['\"](\w+)['\"]\]", lambda m: repr(defaults.get(m[1])), guard)
        names = set(re.findall(r"[A-Za-z_]\w*", guard, re.ASCII)) & set(defaults)
        if len(names) < 2:
            continue
        expr = _comparison(f"not ({guard})", defaults)
        if expr:
            limits.append(expr)
        else:
            unclear.append((names, f"strategy.py 第 {node.lineno} 行 {guard}"))
    return limits, unclear


def _points(core, scans):
    names = list(core)
    for values in itertools.product(*(core[n] for n in names)):
        yield dict(zip(names, values))
    for name, values in scans.items():
        for value in values:
            yield {name: value}


def _automatic_axes(rows, defaults, limits, discrete):
    ranked = sorted((r for r in rows if r["adjustable"]), key=lambda r: _SOURCE_ORDER.index(r["source"]))
    axes, complete = {}, {}
    for row in ranked:
        name = row["name"]
        if name not in discrete:
            axes[name] = _grid(row)
            continue
        convert = int if row["is_int"] else float
        ticks = sorted({convert(v) for v in discrete[name] if Decimal(str(row["min"])) <= v <= Decimal(str(row["max"]))
                        and (not row["is_int"] or int(v) == v)})
        default = defaults[name]
        if len(ticks) < 2 or default not in ticks:
            raise TuneRegistrationError(f"{name} 的明訂刻度缺少凍結預設值或其他候選，請覆審")
        complete[name] = ticks
        middle = default
        if default in (ticks[0], ticks[-1]):
            midpoint = (Decimal(str(ticks[0])) + Decimal(str(ticks[-1]))) / 2
            middle = min(ticks[1:-1] or ticks, key=lambda t: abs(Decimal(str(t)) - midpoint))
        axes[name] = sorted({ticks[0], middle, ticks[-1]})
    names = list(axes)[:3]

    def valid(changes):
        return all(tune_batch.eval_constraint(expr, {**defaults, **changes}) for expr in limits)

    # The registered worker runs a rectangular product. Never enumerate subsets of a long tick list.
    full = {name: complete.get(name, axes[name]) for name in names}
    cover = bool(complete.keys() & full.keys()) and math.prod(map(len, full.values())) <= tune_batch.MAX_CASES
    choices = []
    for name in names:
        values = axes[name]
        if cover and name in complete:
            choices.append([complete[name]])
        else:
            choices.append([v for size in range(len(values), 1, -1) for v in itertools.combinations(values, size)
                            if defaults[name] in v])
    grids = sorted(itertools.product(*choices), key=lambda g: -math.prod(map(len, g)))
    for grid in grids:
        core = {name: list(vals) for name, vals in zip(names, grid)}
        if all(valid(point) for point in _points(core, {})):
            break
    else:
        if cover:
            raise TuneRegistrationError("明訂刻度與參數間約束無法組成完整的合法網格，請覆審取點")
        raise TuneRegistrationError("已知參數約束無法形成每軸至少兩個取值的網格，請覆審取點")
    scans = {}
    for name, coarse in axes.items():
        if name not in core:
            legal = [v for v in complete.get(name, coarse) if valid({name: v})]
            scans[name] = legal if len(legal) <= tune_batch.MAX_CASES else [v for v in coarse if valid({name: v})]
    return core, scans


def _check_module(directory, defaults, points, limits):
    """strategy.py 載入後的 DEFAULTS 須與參數表一致，且接受每個登記取值（不載入行情）。"""
    module = load_module(directory)
    if set(defaults) != set(module.DEFAULTS) or any(type(module.DEFAULTS[k]) is not type(v)
                                                     or module.DEFAULTS[k] != v for k, v in defaults.items()):
        raise TuneRegistrationError("strategy.py 載入後的 DEFAULTS 與凍結參數表不一致")
    for point in points:
        params = {**defaults, **point}
        if not all(tune_batch.eval_constraint(expr, params) for expr in limits):
            raise TuneRegistrationError(f"取值 {point} 不符合已知參數約束")
        try:
            module.Strategy(**params)  # Validate the same request as the optimizer, without loading bars.
        except Exception as exc:
            raise TuneRegistrationError(f"strategy.py 拒絕取值 {point}（{exc}），請覆審範圍或約束") from exc


def _entry(directory, override):
    identity = _freeze(directory)
    sheet, source, defaults, rows = _parameters(directory)
    adjustable = {r["name"] for r in rows if r["adjustable"]}
    if not adjustable:
        # 用戶 2026-12-08 裁定：沒有可調數值參數（全是固定值或類別開關）不滯留，
        # 登記為空網格，只以凍結預設值在調參段回測一次，再照常走後續流程送篩。
        if override is not None:
            raise TuneRegistrationError("凍結規則單沒有可調數值參數，不接受人工網格；系統會以凍結預設值回測一次")
        _check_module(directory, defaults, [{}], [])
        return {"code": directory.name, **identity, "symbol": sheet.info_value("品種"),
                "core": {}, "non_core_scan": {}, "constraints": [], "range_source": {}}
    limits, unclear, discrete = _document_limits(sheet, rows, defaults)
    python_limits, python_unclear = _python_limits(source, defaults)
    limits.extend(python_limits)
    supplied = []
    if override is not None:
        if (not isinstance(override, dict) or set(override) - _AXES or not isinstance(override.get("core"), dict)
                or not isinstance(override.get("non_core_scan", {}), dict)):
            raise TuneRegistrationError("人工網格僅接受 core、non_core_scan、constraints")
        supplied = override.get("constraints", [])
        if not isinstance(supplied, list) or not all(isinstance(e, str) and _comparison(e, defaults)
                                                      and tune_batch.constraint_names(e) for e in supplied):
            raise TuneRegistrationError("人工約束應為包含凍結參數名稱的數值比較")
    for names, detail in unclear + python_unclear:
        if not override or not any((refs := tune_batch.constraint_names(expr)) and names <= refs for expr in supplied):
            raise TuneRegistrationError(f"請覆審「{detail[:200]}」的範圍或約束，登記相關參數的比較式")
    limits = list(dict.fromkeys(limits + supplied))
    if not all(tune_batch.eval_constraint(expr, defaults) for expr in limits):
        raise TuneRegistrationError("凍結預設值未滿足登記的參數約束")
    if override is None:
        core, scans = _automatic_axes(rows, defaults, limits, discrete)
    else:
        core, scans = override["core"], override.get("non_core_scan", {})
    if not 1 <= len(core) <= 3 or set(core) & set(scans) or set(core) | set(scans) != adjustable:
        raise TuneRegistrationError("請選 1 至 3 個數值核心參數，將其餘可調數值列入獨立掃描，略過固定與類別參數")
    for row in rows:
        name = row["name"]
        if not row["adjustable"]:
            continue
        values = (core if name in core else scans)[name]
        if (not isinstance(values, list) or not 1 <= len(values) <= tune_batch.MAX_CASES
                or any(type(v) not in (float, int) or not math.isfinite(v) or not row["min"] <= v <= row["max"]
                       or (row["is_int"] and type(v) is not int) for v in values)):
            raise TuneRegistrationError(f"{name} 的取值型別或範圍不符，須符合 {row['range']}")
        if (len(set(values)) != len(values) or not any(v != row["default"] for v in values)
                or (name in core and len(values) < 2)):
            raise TuneRegistrationError(f"{name} 需要不重複的有效取值，且須包含基準以外的點")
        if name in scans and len(values) + int(row["default"] not in values) > tune_batch.MAX_CASES:
            raise TuneRegistrationError(f"{name} 的掃描連基準最多 {tune_batch.MAX_CASES} 組")
    count = math.prod(len(vals) for vals in core.values()) + int(any(defaults[n] not in vs for n, vs in core.items()))
    if count > tune_batch.MAX_CASES:
        raise TuneRegistrationError(f"核心網格連基準最多 {tune_batch.MAX_CASES} 組")
    _check_module(directory, defaults, itertools.chain(({},), _points(core, scans)), limits)
    return {"code": directory.name, **identity, "symbol": sheet.info_value("品種"),
            "core": core, "non_core_scan": scans, "constraints": limits,
            "range_source": {r["name"]: r["source"] for r in rows if r["adjustable"]}}


def build_entry(directory, *, override=None):
    """Return one deterministic pre-results entry. Source order breaks ties within each provenance."""
    try:
        return _entry(Path(directory), override)
    except (OSError, UnicodeError, AttributeError) as exc:
        raise TuneRegistrationStorageError(str(exc)) from exc
    except (SyntaxError, TypeError, ArithmeticError, RetuneRefused, StrategyLoadError,
            tune_batch.TuneBatchError) as exc:
        raise TuneRegistrationError(str(exc)) from exc


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _git(root, *args, check=True):
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if check and proc.returncode:
        detail = proc.stderr.decode(errors="replace").strip()[:300] or f"git {args[0]} 結束碼 {proc.returncode}"
        raise TuneRegistrationStorageError(f"Git 登記失敗（{detail}）")
    return proc


def _commit(root, path, content):
    rel = path.relative_to(root).as_posix()
    index = _git(root, "show", f":{rel}", check=False)
    if index.returncode == 0 and index.stdout != content:
        raise TuneRegistrationStorageError("清單在 Git 暫存區已有不同內容，請核對檔案")
    created = not path.exists()
    if created:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            try:
                tmp.write(content)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.link(tmp.name, path)
            finally:
                os.unlink(tmp.name)
    if path.read_bytes() != content:
        raise TuneRegistrationStorageError("同一凍結版本已有不同的登記檔案，請核對 Git 和檔案")
    try:
        _git(root, "add", "--", rel)
        _git(root, "commit", "--only", "-m", f"登記 B 類調優清單 {path.stem}", "--", rel)
    except (OSError, TuneRegistrationError):
        if index.returncode and _git(root, "show", f":{rel}", check=False).stdout == content:
            _git(root, "rm", "--cached", "--quiet", "--", rel)
        if created and path.read_bytes() == content and tune_batch._git_head_blob(root, rel) is None:
            path.unlink()
        raise


def register(repo_root, directory, freeze, *, override=None, research_candidate=None):
    """Publish and commit one immutable manifest under a repository-wide registration lock."""
    root, directory = Path(repo_root).resolve(), Path(directory).absolute()
    if (directory.parent != root / "strategies" or directory.parent.is_symlink() or not isinstance(freeze, dict)
            or any((root / p).is_symlink() for p in (".cache", ".cache/tune-registration.lock", "docs", "docs/auto-tune"))):
        raise TuneRegistrationStorageError("策略、凍結或登記目錄無效")
    try:
        (root / ".cache").mkdir(exist_ok=True)
        with (root / ".cache/tune-registration.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            identity = _freeze(directory)
            if type(freeze.get("version")) is not int or any(freeze.get(k) != v for k, v in identity.items()):
                raise TuneRegistrationStorageError("目前凍結版本或指紋與候選記錄不一致")
            digest = hashlib.sha256(_json({"code": directory.name, **identity})).hexdigest()
            token = f"{directory.name}-v{identity['version']}-{digest}"
            path = root / "docs" / "auto-tune" / (token + ".json")
            if path.is_symlink():
                raise TuneRegistrationStorageError("登記清單不接受符號連結")
            rel = path.relative_to(root).as_posix()
            if tune_batch._git_head_blob(root, rel) is not None:
                data, _ = tune_batch.load_manifest(path, root)
                entries = data["strategies"]
                if len(entries) != 1 or any(entries[0].get(k) != v for k, v in {"code": directory.name, **identity}.items()):
                    raise TuneRegistrationStorageError("已提交的清單與凍結版本不一致")
                if research_candidate is not None and data.get("research_candidate") != research_candidate:
                    raise TuneRegistrationError("此凍結版本已有不同的正式調優清單，不能替換其事前提名")
                if override is not None and build_entry(directory, override=override) != entries[0]:
                    raise TuneRegistrationError("同一凍結版本已登記，不能更換調優網格")
                return path
            entry = build_entry(directory, override=override)
            tune_batch.preflight(entry, strategies_dir=root / "strategies", repo_root=root)
            if _freeze(directory) != identity or any(entry[k] != identity[k] for k in _IDENTITY):
                raise TuneRegistrationStorageError("登記過程中凍結版本已改變")
            data = {"schema": tune_batch.SCHEMA, "manifest_id": token, "strategies": [entry],
                    "rules": dict(tune_batch.DEFAULT_RULES),
                    "workers": ["local", "windows-office", "windows-mt4"],
                    "registration": "reviewed" if override is not None else "automatic",
                    "selection_policy": "依人工複審的網格與約束。" if override is not None else
                                        "凍結版本無可調數值參數，只在調參段跑凍結預設值一次；"
                                        "基準筆數達下限且每筆期望大於 0 即照原版送篩，否則第一批不合格。"
                                        if not entry["core"] else
                                        "原文、用戶裁定、轉述、AI補完依序，同來源按規則單表序。"
                                        "最多三個核心參數，明訂刻度的網格連基準在 32 組內時跑齊。"
                                        "超過上限或沒有明訂刻度時取下限、預設值及上限，預設值在端點時補中點。"
                                        "依明載約束保留最大合規網格，其餘數值參數各自掃描。"}
            if research_candidate is not None:
                data["research_candidate"] = research_candidate
            data["manifest_sha256"] = hashlib.sha256(_json(data)).hexdigest()
            tune_batch.validate_manifest(data)
            path.parent.mkdir(parents=True, exist_ok=True)
            _commit(root, path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode() + b"\n")
            tune_batch.load_manifest(path, root)
            return path
    except (OSError, UnicodeError, SyntaxError, TypeError, AttributeError, RetuneRefused, tune_batch.TuneBatchError) as exc:
        raise TuneRegistrationStorageError(str(exc)) from exc
