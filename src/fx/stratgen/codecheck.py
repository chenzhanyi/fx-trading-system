"""strategy.py 的靜態檢查：只用 ast 和 tokenize 讀代碼，不 import、不執行。

目標是擋住無意和偷懶的越界，不是擋住蓄意攻擊（Python 裡靜態檢查封不死）；截斷測試是第二道。
"""
from __future__ import annotations

import ast
import io
import re
import tokenize

from .sheet import param_default

TAG_RE = re.compile(r"\[([A-Z]+\d+)\]")

ALLOWED_IMPORTS = {"math", "numpy", "dataclasses", "typing", "__future__", "fx.indicators",
                   "fx.backtest.strategy", "fx.backtest.symbol_info"}
LOAD_PACKAGE = "fx.strategies"            # 策略模塊加載時的包名（見 strategies/loader.py）

BANNED_NAMES = {"getattr", "setattr", "delattr", "hasattr", "vars", "globals", "locals", "eval", "exec",
                "compile", "__import__", "open", "input", "breakpoint", "dir", "help", "exit", "quit"}
INTROSPECTION_ATTRS = {"gi_frame", "gi_code", "cr_frame", "cr_code", "ag_frame", "ag_code", "f_back",
                       "f_locals", "f_globals", "f_builtins", "f_code", "tb_frame", "tb_next"}
STRING_EVAL_ATTRS = {"eval", "query"}     # DataFrame.eval / query 吃字符串表達式
RANDOM_ATTRS = {"random", "default_rng", "RandomState", "Generator", "seed", "shuffle", "permutation"}
CLOCK_CALL_ATTRS = {"now", "today", "utcnow", "time_ns", "perf_counter", "monotonic", "process_time"}
FILE_ATTRS = {"load", "save", "savez", "savez_compressed", "savetxt", "loadtxt", "genfromtxt", "fromfile",
              "tofile", "memmap", "fromregex", "DataSource", "to_csv", "to_pickle", "to_parquet", "to_json",
              "to_excel", "to_hdf", "to_sql", "to_feather", "to_html", "to_latex", "to_markdown",
              "to_clipboard", "to_stata", "to_orc", "to_xml"}
# 字面數字白名單：0、±1、±2 這類結構性常數（下標、前一根、取中間價除以 2），以及 0.5。
# -2 加進來是因為「前一根」寫成下標就是 [-2]。
ALLOWED_NUMBERS = {0, 1, 2, -1, -2, 0.5}
# 策略可用的 ctx 屬性（與系統 prompt 第二部分第 3 條一致）。只查名字就叫 ctx 的變量。
CTX_ATTRS = {"bars", "now", "position", "equity", "symbol", "timeframe", "round_price",
             "closed_trades", "order"}
# ctx.cot 只在 Strategy 類宣告了 COT_REQUIREMENTS、且任務有已核准 COT 契約時可用（見 src/fx/data/cot_context.py）；
# 契約與逐決策證據的一致性由 loader / verify / 抽查 / 凍結再把關。
COT_CTX_ATTR = "cot"
COT_DECLARATION = "COT_REQUIREMENTS"
FORMAT_PEEK_RE = re.compile(r"\{[^{}]*[.\[]_")


class Finding:
    __slots__ = ("level", "check", "msg", "line")

    def __init__(self, level, check, msg, line=None):
        self.level, self.check, self.msg, self.line = level, check, msg, line


def resolve_import(module: str | None, level: int) -> str:
    """相對 import 按加載包 fx.strategies 解析成絕對模塊名。"""
    if level == 0:
        return module or ""
    parts = LOAD_PACKAGE.split(".")
    base = parts[: len(parts) - (level - 1)] if level - 1 <= len(parts) else []
    return ".".join([*base, *( [module] if module else [])])


def _allowed_module(name: str) -> bool:
    if name in ALLOWED_IMPORTS:
        return True
    if name.startswith("numpy.") and not name.startswith("numpy.random"):
        return True
    return False


def comment_tags(source: str) -> dict[str, list[int]]:
    """代碼註釋裡的 [E1] 標註：編號 → 行號列表。"""
    tags: dict[str, list[int]] = {}
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            for m in TAG_RE.finditer(tok.string):
                tags.setdefault(m.group(1), []).append(tok.start[0])
    return tags


def find_defaults(tree: ast.Module, name: str = "DEFAULTS"):
    """模塊頂層的 DEFAULTS = {...}（或 RANGES）：返回 (節點, 值或 None, 錯誤說明)。"""
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            try:
                val = ast.literal_eval(node.value)
            except Exception:
                return node, None, f"{name} 必須是直接寫出的字典（只含名稱和數字）"
            if not isinstance(val, dict):
                return node, None, f"{name} 必須是字典"
            return node, val, None
    return None, None, f"模塊頂層沒有 {name} 字典"


def _number_nodes(tree, skip: set[int]):
    """字面數字（負號併入），跳過 skip 裡的節點子樹。"""
    stack = [tree]
    while stack:
        n = stack.pop()
        if id(n) in skip:
            continue
        if (isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd))
                and isinstance(n.operand, ast.Constant) and _is_num(n.operand.value)):
            v = n.operand.value
            yield n, (-v if isinstance(n.op, ast.USub) else v)
            continue
        if isinstance(n, ast.Constant) and _is_num(n.value):
            yield n, n.value
            continue
        stack.extend(ast.iter_child_nodes(n))


def _is_num(v) -> bool:
    return isinstance(v, (int, float, complex)) and not isinstance(v, bool)


def declares_cot_requirements(tree: ast.Module) -> bool:
    """模塊頂層 Strategy 類的類體裡直接賦值了 COT_REQUIREMENTS。"""
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Strategy":
            for item in node.body:
                targets = item.targets if isinstance(item, ast.Assign) else \
                    [item.target] if isinstance(item, ast.AnnAssign) and item.value is not None else []
                if any(isinstance(t, ast.Name) and t.id == COT_DECLARATION for t in targets):
                    return True
    return False


def check_code(source: str, *, sheet_ids: set[str], deleted_ids: set[str], params: dict | None,
               cot_bound: bool | None = None) -> list[Finding]:
    """params：參數表 {名稱: (預設值, 是否整數, 最小, 最大)}；None 表示參數表本身有錯，跳過逐項比對。

    cot_bound：任務是否有已核准 COT 契約（None 表示調用方不知道，只看類上的宣告）。
    ctx.cot 只在 Strategy 類宣告了 COT_REQUIREMENTS 且 cot_bound 不是 False 時放行。

    可選的模塊頂層 RANGES = {名稱: (最小, 最大)}（構造時查範圍用）與 DEFAULTS 一樣不算字面數字，
    但寫了就必須與參數表的允許範圍逐項相同。
    """
    out: list[Finding] = []
    E = lambda c, m, ln=None: out.append(Finding("error", c, m, ln))     # noqa: E731
    W = lambda c, m, ln=None: out.append(Finding("warning", c, m, ln))   # noqa: E731
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        E("C00", f"strategy.py 第 {e.lineno} 行語法錯誤：{e.msg}", e.lineno)
        return out

    # C00 結構
    if not any(isinstance(n, ast.ClassDef) and n.name == "Strategy" for n in tree.body):
        E("C00", "模塊頂層沒有 Strategy 類")
    dnode, defaults, derr = find_defaults(tree)
    if derr:
        E("C00" if dnode is None else "C02", derr, getattr(dnode, "lineno", None))

    # C01 規則編號 ↔ 代碼標註
    try:
        tags = comment_tags(source)
    except (tokenize.TokenError, IndentationError) as e:
        tags = {}
        E("C01", f"讀不出代碼註釋：{e}")
    for rid in sorted(sheet_ids - set(tags), key=_id_key):
        E("C01", f"規則 {rid} 在代碼裡找不到 # [{rid}] 標註")
    for rid, lines in sorted(tags.items(), key=lambda kv: _id_key(kv[0])):
        if rid in sheet_ids:
            continue
        if rid in deleted_ids:
            E("C01", f"代碼標了 [{rid}]，但規則單上 {rid} 已刪除", lines[0])
        elif rid[0] == "Q":
            E("C01", f"代碼標了 [{rid}]：未決問題不能在代碼裡實現，要先由用戶裁定、落到規則", lines[0])
        else:
            E("C01", f"代碼標了 [{rid}]，但規則單上沒有這條規則", lines[0])

    # C02 DEFAULTS ↔ 參數表
    if defaults is not None and params is not None:
        for k in defaults:
            if not isinstance(k, str):
                E("C02", f"DEFAULTS 的鍵 {k!r} 不是字符串", dnode.lineno)
        names = {k for k in defaults if isinstance(k, str)}
        for k in sorted(names - set(params)):
            E("C02", f"DEFAULTS 有 {k}，參數表沒有", dnode.lineno)
        for k in sorted(set(params) - names):
            E("C02", f"參數表有 {k}，DEFAULTS 沒有", dnode.lineno)
        for k in sorted(names & set(params)):
            v, (want, is_int) = defaults[k], params[k][:2]
            if isinstance(want, bool):
                if v is not want:
                    E("C02", f"DEFAULTS[{k!r}] = {v!r}，參數表預設開關是 {want!r}", dnode.lineno)
            elif isinstance(v, bool) or not isinstance(v, (int, float)):
                E("C02", f"DEFAULTS[{k!r}] = {v!r} 不是數字", dnode.lineno)
            elif float(v) != float(want):
                E("C02", f"DEFAULTS[{k!r}] = {v!r}，參數表預設值是 {want!r}", dnode.lineno)
            elif is_int != isinstance(v, int):
                kind = "整數" if is_int else "小數"
                E("C02", f"DEFAULTS[{k!r}] = {v!r}，參數表寫的是{kind}（{want!r}），寫法要一致", dnode.lineno)

    rnode, ranges, rerr = find_defaults(tree, "RANGES")
    if rnode is not None and rerr:
        E("C02", rerr, rnode.lineno)
    elif ranges is not None and params is not None:
        for k in sorted(set(ranges) - set(params)):
            E("C02", f"RANGES 有 {k}，參數表沒有", rnode.lineno)
        for k in sorted(set(ranges) & set(params)):
            v, want = ranges[k], tuple(params[k][2:])
            if isinstance(params[k][0], bool):
                if not isinstance(v, tuple) or len(v) != 2 or any(a is not b for a, b in zip(v, want)):
                    E("C02", f"RANGES[{k!r}] 應對應參數表的開關範圍 {want}", rnode.lineno)
            elif (not isinstance(v, tuple) or len(v) != 2
                    or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in v)):
                E("C02", f"RANGES[{k!r}] 應寫成 (最小, 最大)", rnode.lineno)
            elif None not in want and (float(v[0]), float(v[1])) != (float(want[0]), float(want[1])):
                E("C02", f"RANGES[{k!r}] = {v!r}，參數表允許範圍是 {want[0]}–{want[1]}", rnode.lineno)

    # C03–C07 逐節點
    cot_ok = declares_cot_requirements(tree) and cot_bound is not False
    for n in ast.walk(tree):
        ln = getattr(n, "lineno", None)
        if isinstance(n, ast.Attribute):
            a = n.attr
            if (isinstance(n.value, ast.Name) and n.value.id == "ctx" and not a.startswith("_")
                    and a not in CTX_ATTRS):
                if a == COT_CTX_ATTR and not cot_ok:
                    E("C09", "用了 ctx.cot：只有任務帶已核准 COT 契約、且 Strategy 類宣告了完全相同的 "
                             f"{COT_DECLARATION} 時才可用" + ("（此任務沒有已核准 COT 契約）" if cot_bound is False else ""), ln)
                elif a != COT_CTX_ATTR:
                    E("C09", f"用了 ctx.{a}：ctx 只提供 {'、'.join(sorted(CTX_ATTRS))}"
                             f"（{COT_DECLARATION} 宣告時另有 cot）", ln)
            if a.startswith("_"):
                E("C03", f"訪問了以底線開頭的屬性 .{a}", ln)
            elif a in INTROSPECTION_ATTRS:
                E("C03", f"訪問了運行時內省屬性 .{a}（可借此翻到引擎內部的數據）", ln)
            if a in RANDOM_ATTRS:
                E("C06", f"用了隨機數（.{a}）", ln)
            if a in FILE_ATTRS or a.startswith("read_"):
                E("C07", f"用了讀寫文件的函數 .{a}", ln)
            if a in STRING_EVAL_ATTRS:
                E("C04", f"用了按字符串求值的 .{a}()", ln)
        elif isinstance(n, ast.Name):
            if n.id in BANNED_NAMES:
                E("C04", f"用了禁用的內置函數 {n.id}", ln)
            elif n.id.startswith("__"):
                E("C03", f"用了以雙底線開頭的名字 {n.id}", ln)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in CLOCK_CALL_ATTRS:
            E("C06", f"用了系統時間（.{n.func.attr}()）；當前時刻只能用 ctx.now", ln)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and FORMAT_PEEK_RE.search(n.value):
            E("C03", "字符串格式化裡訪問了以底線開頭的屬性", ln)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            _check_import(n, E)

    # C10 寫死點值：換品種跑會按錯的單位算止損和手數
    from . import pointsize
    try:
        values = pointsize.spec_values()
    except Exception:                                   # 讀不到品種規格就不查這一條
        values = set()
    for line, what in pointsize.find(source, values):
        W("C10", f"把點值寫死在代碼裡（{what}）；改用 fx.backtest.symbol_info 的 point_size(ctx.symbol) / "
                 "tick_size(ctx.symbol)，否則這份策略不能換品種試跑", line)

    # C08 字面數字
    skip = {id(n.value) for n in (dnode, rnode) if n is not None and getattr(n, "value", None) is not None}
    for node, v in _number_nodes(tree, skip):
        if isinstance(v, complex) or v not in ALLOWED_NUMBERS:
            W("C08", f"DEFAULTS 之外出現字面數字 {v!r}；可調的數字應進參數表", getattr(node, "lineno", None))
    return out


def _check_import(n, E):
    ln = n.lineno
    if isinstance(n, ast.Import):
        for a in n.names:
            if not _allowed_module(a.name):
                E("C05", f"import {a.name} 不在白名單（只許 {_allowed_text()}）", ln)
            if a.name.split(".")[0] in ("time", "datetime", "random") or a.name.startswith("numpy.random"):
                E("C06", f"import {a.name}：不許用系統時間或隨機數", ln)
        return
    mod = resolve_import(n.module, n.level)
    shown = "." * n.level + (n.module or "")
    if mod in ("fx", "numpy") or _allowed_module(mod):
        for a in n.names:
            full = f"{mod}.{a.name}"
            if mod in ("fx",) and not _allowed_module(full):
                E("C05", f"from {shown} import {a.name} 不在白名單（只許 {_allowed_text()}）", ln)
            if (mod == "numpy" or mod.startswith("numpy.")) and a.name == "random":
                E("C06", f"from {shown} import random：不許用隨機數", ln)
            if a.name == "*":
                E("C05", f"from {shown} import *：請逐個寫出要用的名字", ln)
        return
    E("C05", f"from {shown} import … 不在白名單（只許 {_allowed_text()}）", ln)
    if mod.split(".")[0] in ("time", "datetime", "random") or mod.startswith("numpy.random"):
        E("C06", f"from {shown} import …：不許用系統時間或隨機數", ln)


def _allowed_text() -> str:
    return "、".join(sorted(ALLOWED_IMPORTS))


def _id_key(rid: str):
    m = re.match(r"([A-Z]+)(\d+)", rid)
    order = "DEFSXPQ"
    return (order.index(m.group(1)) if m and m.group(1) in order else 9, int(m.group(2)) if m else 0, rid)


def table_params(sheet_params) -> dict | None:
    """參數表 → {名稱: (預設值, 是否整數, 最小, 最大)}；預設值讀不出來的跳過。"""
    from .sheet import param_range
    out = {}
    for p in sheet_params:
        v = param_default(p)
        if v is None:
            continue
        lo, hi = param_range(p) or (None, None)
        out.setdefault(p.name, (v, isinstance(v, int), lo, hi))
    return out
