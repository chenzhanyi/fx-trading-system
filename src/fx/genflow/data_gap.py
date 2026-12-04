"""Validate a rule writer's claim about unavailable author-required market data."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from . import codex, state

# These inputs have no equivalent in the single-symbol FX bar/context API.
# A category alone never decides a task: an observed source read and an
# affirmative author rule are also required. COT is handled by its own binding.
KINDS = {
    "order_book": r"委託簿|委托簿|訂單簿|订单簿|市場深度|市场深度|盤口|盘口|order[ -]?book|market depth|level[ -]?(?:2|ii)\b|\bL2\b",
    "trade_ticks": r"逐[筆笔](?:實際|实际)?成交|主動[買賣]|主动[买卖]|footprint|time and sales|trade[ -]ticks?|aggressor|executed trades",
    "volume_at_price": r"逐[價价](?:位)?成交量|(?:真實|真实|交易所|實際|实际)成交量(?:分[布佈]|[價价]格分[布佈])|成交量[價价]格分[布佈]|volume[ -]at[ -]price|(?:trade|tick)[- ]based volume profile|exchange volume profile",
    "centralized_volume": r"(?:股票|交易所|期貨|期货|集中市場|集中市场|真實|真实|實際|实际)(?:市場|市场)?成交量|(?:exchange|centralized|actual|real|stock)[ -](?:traded[ -])?volume",
    "options_chain": r"期[權权](?:[鏈链]|持[倉仓]量|報價|报价|隱含波動率|隐含波动率)|options? (?:chain|quotes?|open interest|implied volatility)",
    "retail_sentiment": r"散[戶户](?:持[倉仓]|多空比|情[緒绪])|retail (?:positioning|sentiment|long.short ratio)|myfxbook",
    "macro_events": r"經濟日[曆历]|经济日历|財經日[曆历]|财经日历|實際公[布佈]值|实际公布值|經濟數據公[布佈]|经济数据公布|(?:非[農农]|CPI|FOMC).{0,8}(?:公[布佈]|[發发]布|[會会][議议])|economic calendar|economic releases?|news feed|news calendar",
    "cross_symbol_prices": (r"(?<![A-Z0-9])(?:EUR|USD|CHF|JPY|CAD|GBP|NZD|AUD|XAU)\s*[/_ -]?\s*"
                           r"(?:EUR|USD|CHF|JPY|CAD|GBP|NZD|AUD)(?![A-Z0-9])|\b(?:DXY|VIX|SPX)\b|美元指[數数]"),
    "external_indicator": r"外部(?:專有|专有|付費|付费|私有)(?:資料|数据|數據|指標|指标|訊號|信号)|(?:專有|专有|付費|付费|私有)(?:指標|指标|訊號|信号)(?:資料源|数据源|數據源|服務|服务)|(?:proprietary|paid|private) (?:signal|indicator|data) (?:feed|service|series)",
}
_REQUIRED = re.compile(r"必[須须]|需要|必要|依[賴赖]|僅當|仅当|才(?:能|可|做|入|進|进|開|开)|作為|作为|入[場场]|出[場场]|[開开]倉|开仓|做多|做空|止[損损盈]|觸發|触发|過濾|过滤|must|requir|only (?:when|if)|enter|entry|exit|trigger|filter|stop.loss", re.I)
_OPTIONAL = re.compile(
    r"(?:取消|移除|排除|不用作|是否需要|是否採用|是否采用|待核實|待核实|待確認|待确认|與[^。；]{0,12}無關|与[^。；]{0,12}无关)|不(?:用|看|採用|采用|使用|需要|需|依賴|依赖|依靠|要求|作[為为]|必)|無[須需]|无[须需]|毋[须須]|非必要|不一定|可[選选]|僅供|仅供|只供|只作參考|只作参考|"
    r"(?:可|亦可|也可|可用|可以用|允許|允许).{0,15}(?:替代|代替|取代)|改用|備用方案|备用方案|替代方案|"
    r"\b(?:optional|not (?:required|necessary|needed)|without (?:using|requiring)|need not|do(?:es)? not (?:use|need|require)|instead|alternative|(?:may|can) (?:substitute|use))\b", re.I)
_NO_EQUIVALENT = re.compile(
    r"無|无|缺|沒有|没有|未提供|不(?:同|含|能|足|等[價价]|可|提供|記錄|记录|包含|反映|代表)|"
    r"(?:只|僅|仅)(?:有|含|提供|反映|記錄|记录)|cannot|can't|does not|do not|not (?:record|available|equivalent)|"
    r"missing|lacks?|unavailable|insufficient|only (?:has|contains|records)|no (?:equivalent|field|record)", re.I)
_EQUIVALENT_AVAILABLE = re.compile(
    r"(?<!不)(?<!無)(?<!无)(?:可|可以|能|可以用).{0,12}(?:等[價价]替代|等[價价]重建|完全替代)|"
    r"(?<!not )(?<!no )equivalent (?:is available|exists)|can (?:fully|exactly) (?:replace|reconstruct)", re.I)
_ADVICE = re.compile(r"第三方|補充假設|补充假设|模型建議|模型建议|AI\s*(?:的)?[建假]|建議研究|建议研究|未定義|未定义|未決問題|未决问题|材料覆蓋|材料覆盖|能力與數據|能力与数据|母項|母项|參考資料|参考资料|third.party|suggestions?", re.I)
_EXAMPLE = re.compile(
    r"例如|比如|[舉举圖图範范示]例|示[範范]|演示|\b(?:examples?|for instance|illustrations?|demonstrations?)\b|\be\.g\.", re.I)
_CLAUSE_END = re.compile(r"[。！？!?；;\n]|(?<=\w)(?<!\be\.g)\.\s+", re.I)
_MARKET = KINDS["cross_symbol_prices"]
_MARKET_ALTERNATIVES = re.compile(rf"(?:{_MARKET})\s*(?:或(?:者)?|\bor\b)\s*(?:{_MARKET})", re.I)
_PICK_MARKET = re.compile(
    r"任[選选](?:其中)?一(?:個|个|種|种)?(?:交易)?(?:品[種种]|[貨货][幣币][對对])|\bany (?:one )?(?:currency pair|instrument)\b", re.I)


class SourceReads:
    """Match actual successful provider reads to staged source files, including Claude tool results."""

    def __init__(self, workspace: Path, paths: list[Path]):
        self.workspace = workspace
        self.paths = {str(p.resolve()): p.name for p in paths if p.is_file()}
        self.codex_reads = {name: codex.Events(workspace, [Path(path)]) for path, name in self.paths.items()}
        self.pending = {}
        self.read = set()

    def observe(self, event: dict):
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "command_execution" and item.get("exit_code") == 0:
            for name, matcher in self.codex_reads.items():
                if name not in self.read and matcher._reads_material(item.get("command") or ""):
                    self.read.add(name)
        message = event.get("message")
        for part in (message.get("content") or ()) if isinstance(message, dict) else ():
            if not isinstance(part, dict):
                continue
            if event.get("type") == "assistant" and part.get("type") == "tool_use" and part.get("name") == "Read":
                name = (part.get("input") or {}).get("file_path")
                if isinstance(name, str) and part.get("id"):
                    try:
                        source = self.paths.get(str((self.workspace / name).resolve()))
                    except (OSError, ValueError):
                        continue
                    if source:
                        self.pending[part["id"]] = source
            elif event.get("type") == "user" and part.get("type") == "tool_result":
                name = self.pending.pop(part.get("tool_use_id"), None)
                if name and not part.get("is_error"):
                    self.read.add(name)


def author_lines(text: str, filename: str):
    """Eligible lines in platform-rendered packets or human rulings, with their full context."""
    if filename != state.ORIGINAL_NAME:
        if not text.startswith("# 用戶裁定（"):
            return
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("> ") or line.startswith("- 選擇：("):
                yield line
        return
    packet = "## 原作者規則（轉述）" in text and "## 視頻信息" in text
    headings = {}
    section = ""
    for line in text.splitlines():
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            level = len(heading[1])
            section = heading[2].strip()
            headings = {depth: title for depth, title in headings.items() if depth < level}
            headings[level] = section
            continue
        if any(_ADVICE.search(title) or _EXAMPLE.match(title) for title in headings.values()) or _ADVICE.search(line):
            continue
        if packet:
            if section.startswith("證據索引") and line.startswith("|"):
                cells = line.strip("|").split("|")
                if len(cells) == 5:
                    yield cells[3].strip()
                continue
            if section not in ("核心想法（轉述）", "原作者規則（轉述）"):
                continue
        yield line


def check(block: dict, directory: Path, audit_rows: list[dict], read_sources: set[str], symbol: str):
    """Return the verified evidence or a reason it needs a person's decision."""
    keys = ("data_kind", "source_file", "source_quote", "required_for", "no_equivalent_reason")
    if any(not isinstance(block.get(k), str) or not 0 < len(block[k].strip()) <= 1200 for k in keys):
        return None, "資料缺口結論缺少必要欄位或引文"
    evidence = {k: block[k].strip() for k in keys}
    kind, name, quote = (evidence[k] for k in keys[:3])
    if kind not in KINDS:
        return None, "資料種類未核實為本引擎缺少的行情"
    explanation = evidence["no_equivalent_reason"]
    if not _NO_EQUIVALENT.search(explanation) or _EQUIVALENT_AVAILABLE.search(explanation):
        return None, "未說明為何已提供資料無法等價重建該條件"
    staged = next((row for row in audit_rows if row["name"] == name), None)
    if staged is None or (name != state.ORIGINAL_NAME and not name.startswith("裁定-")):
        return None, "缺口未引用本策略的原始說明或用戶裁定"
    if name not in read_sources:
        return None, "生成工具未成功讀取所引用的來源"
    path = directory / name
    if path.is_symlink() or not path.is_file():
        return None, "引用的來源檔案無效"
    if path.stat().st_size != staged["staged_size_bytes"]:
        return None, "引用的來源已在本步被改動"
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != staged["staged_sha256"]:
        return None, "引用的來源已在本步被改動"
    lines = list(author_lines(raw.decode("utf-8"), name))
    pattern = re.compile(KINDS[kind], re.I)
    own_symbol = None
    if kind == "cross_symbol_prices":
        pair = re.sub(r"[^A-Z0-9]", "", symbol.upper())
        if len(pair) == 6:
            own_symbol = re.compile(re.escape(pair[:3]) + r"\s*[/_ -]?\s*" + re.escape(pair[3:]), re.I)
    required_clauses = [clause for clause in _CLAUSE_END.split(quote)
                        if pattern.search(own_symbol.sub("", clause) if own_symbol else clause)
                        and _REQUIRED.search(clause) and not _OPTIONAL.search(clause)]
    if not required_clauses:
        return None, "引文沒有指出該類行情是作者的必要條件"

    def confirms(line):
        if quote not in line or _OPTIONAL.search(line):
            return False
        # Also check the author's surrounding clause when the quoted part omits its introduction.
        for clause in _CLAUSE_END.split(line):
            if _EXAMPLE.search(clause) or not any(part in clause for part in required_clauses):
                continue
            if kind == "cross_symbol_prices" and _PICK_MARKET.search(clause):
                continue
            if own_symbol and any(own_symbol.search(choice.group()) for choice in _MARKET_ALTERNATIVES.finditer(clause)):
                continue
            return True
        return False

    if not any(confirms(line) for line in lines):
        return None, "必要條件引文不在作者規則或人工裁定，或原句屬示例、可選、否定或容許替代"
    if any(pattern.search(line) and _OPTIONAL.search(line) for line in lines):
        return None, "原文同時提及可選、否定或替代用法，待確認"
    for other in audit_rows:
        if other["name"] == name or not other["name"].startswith("裁定-"):
            continue
        ruling = directory / other["name"]
        if ruling.is_symlink() or not ruling.is_file() or ruling.stat().st_size != other["staged_size_bytes"]:
            return None, "已有裁定在本步被改動，待確認"
        content = ruling.read_bytes()
        if hashlib.sha256(content).hexdigest() != other["staged_sha256"]:
            return None, "已有裁定在本步被改動，待確認"
        if any(pattern.search(line) and _OPTIONAL.search(line)
               for line in author_lines(content.decode("utf-8"), ruling.name)):
            return None, "已有人工裁定取消、放寬或替代這項原始條件，待確認"
    return {**evidence, "staged_sha256": staged["staged_sha256"]}, None
