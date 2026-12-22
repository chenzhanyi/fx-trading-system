"""Remove historical strategy performance claims from rendered source text.

The inbox contains a mixture of rules, market facts, hypothetical expectancy
examples, and author-reported outcomes.  This module classifies local clauses
and redacts only the result clause, so a neighboring entry rule or parameter
survives.
"""
from __future__ import annotations

import re

from .reported_metrics import metric_spans

RESULT_CUT = "〔成績宣稱已裁掉〕"

_HYPOTHETICAL = re.compile(
    r"(?:\bif\b|\bwould\b|\bcould lose up to\b|\blet'?s say\b|\bfor example\b|"
    r"\blose up to\b|\bcome out on top\b|"
    r"hypothetical|expectancy|mathematical|break.?even math|\bassuming\b|"
    r"如果|若|假设|假設|即使|哪怕|纵使|縱使|数学|數學|演算|期望值|推演|理论|理論)", re.I,
)
_COT_MARKET_FACT = re.compile(
    r"\b(?:COT|CFTC|commitment of traders|net positions?|longs?|shorts?)\b|"
    r"\b(?:净多|净空|多单|空单|持仓|淨多|淨空|多倉|空倉)\b", re.I,
)
_QUESTION = re.compile(r"(?:\?|？|可检验问题|可檢驗問題|能否|是否能够|是否能|能不能)")
_TARGET_ONLY = re.compile(
    r"(?:\b(?:target|goal|aim|aiming|objective)\b|目标|目標|目标值|目標值|目標勝率|目标胜率)"
    r"[^。！？!?；;\n]{0,55}(?:win\s*-?rate|winning\s+rate|return|profit|"
    r"胜率|勝率|回报|回報|收益|利润|利潤)|"
    r"(?:win\s*-?rate|winning\s+rate|胜率|勝率)[^。！？!?；;\n]{0,30}"
    r"(?:is|as|of|为|為|作为|作為|设为|設為)(?:\s+our)?\s*(?:the\s+)?(?:target|goal|aim|目标|目標)|"
    r"(?:以\s*)?\d+(?:[.,]\d+)?\s*[%％]\s*(?:的\s*)?(?:win\s*-?rate|winning\s+rate|胜率|勝率)"
    r"[^。！？!?；;\n]{0,24}(?:为目标|為目標|作为目标|作為目標|as\s+(?:a\s+)?target)|"
    r"(?:I|we|作者|我)?\s*(?:expect(?:ed|ing)?|forecast|project(?:ed)?)\b[^。！？!?；;\n]{0,30}"
    r"(?:return|profit|收益|回报|回報|利润|利潤|胜率|勝率)[^。！？!?；;\n]{0,16}\d+(?:[.,]\d+)?\s*[%％]", re.I,
)
_ACHIEVED = re.compile(
    r"(?:achieved|achieves|reached|hit|made|earned|generated|returned|won|lost|"
    r"实现|實現|达到|達到|斩获|斬獲|获利|獲利|盈利|回测结果|回測結果|兑现|應驗|应验|命中|止盈|止损)", re.I,
)

_ACCURACY = re.compile(
    r"(?:此前|之前|前一次|前期|几天前|\d+天前|公开分析|公开预判|连续\s*\d*\s*次|"
    r"previous\s+(?:public\s+)?(?:analysis|call|prediction|forecast)|"
    r"(?:we\s+)?(?:said|called|predicted|anticipated|forecast)\b|"
    r"prior\s+(?:analysis|prediction|forecast|call))"
    r"[^。！？!?；;\n]{0,180}"
    r"(?:精准|精确|准确|应验|兑现|验证|达成|全部.*(?:对|准|应验|兑现)|"
    r"100\s*%|all\s+(?:came\s+true|correct|right)|exactly\s+what\s+(?:we\s+)?(?:expected|anticipated|happened)|"
    r"(?:came\s+true|proved\s+correct|was\s+right|played\s+out\s+exactly)|"
    r"(?:previous\s+analysis|prior\s+analysis|此前分析|之前分析|此前预判|之前預判)"
    r"[^。！？!?；;\n]{0,260}(?:anticipated|predicted|预判|預判)[^。！？!?；;\n]{0,100}"
    r"(?:exactly what happened|正如.{0,20}(?:发生|發生)|精准发生|精準發生)|"
    r"(?:previous\s+analysis|prior\s+analysis|此前分析|之前分析|此前预判|之前預判)"
    r"[^。！？!?；;\n]{0,200}(?:exactly what happened|正如.{0,20}(?:发生|發生))"
    r"[^。！？!?；;\n]{0,100}(?:anticipated|predicted|预判|預判))", re.I,
)

_PARTIAL_POSITION_RULE = re.compile(
    r"(?:(?:平仓|平倉|平掉|減倉|减仓|关闭|關閉|close|closing|take\s+half\s+off|scale\s+out)"
    r"[^。！？!?；;\n]{0,28}\d+(?:[.,]\d+)?\s*[%％]|"
    r"\d+(?:[.,]\d+)?\s*[%％]\s*(?:仓位|倉位|position))", re.I,
)
_EXECUTION_PROFIT_RULE = re.compile(
    r"(?:(?:rely\s+on|use|using|via|through)\b.{0,100}(?:exit\s+)?(?:signal|cross|exit)"
    r".{0,80}(?:capture|protect|lock\s+in).{0,40}(?:profit|profits|gain)|"
    r"(?:依靠|利用|透過).{0,100}(?:出局|出场|出場|退出|信号|訊號|交叉)"
    r".{0,80}(?:榨取|锁定|鎖定|保护|保護).{0,40}(?:利润|利潤|收益|回报|回報))", re.I,
)
_PROFIT_PROTECTION_RULE = re.compile(
    r"(?:(?:ATR\s+)?(?:追踪|追蹤)?止损.{0,150}(?:唯一出场|出场手段|出場手段|exit|stop)"
    r".{0,100}(?:提前保护利润|保護利潤|保护利润)|"
    r"(?:trailing\s+stop|exit\s+rule|exits?).{0,100}(?:protect|lock\s+in).{0,30}profits?)", re.I,
)

_AGGREGATE = re.compile(
    r"(?:\b\d+(?:[.,]\d+)?\s*[%％]\s*(?:的\s*)?(?:win\s*-?rate|winning\s+rate|return|profit|"
    r"profitability|drawdown|accuracy|accurate|收益|回报|回報|利润|利潤|胜率|勝率|回撤)|"
    r"(?:win\s*-?rate|winrate|winning\s+rate|胜率|勝率|盈利率|收益率|回报率|回報率|"
    r"获利|獲利|累计获利|累計獲利|累计收益|累計收益|净利|淨利|"
    r"profit\s*factor|盈利因子|利润系数|利潤係數|total\s+(?:profit|return)|总收益|總收益|"
    r"总回报|總回報|最大回撤|maximum\s+draw\s*down|annual(?:ized)?\s+return|"
    r"returns?\s+(?:of\s+)?\d+(?:[.,]\d+)?\s*[%％]?\s*(?:per\s+year|annually))"
    r"(?:\s*(?:is|was|at|of|from|reached|about|around|stands?|stands\s+at|"
    r"[是為为達达至约約高低很都升從从有創创])){0,4}\s*(?:[$€£]?\d|high|low|great|excellent|strong|extremely|very)|"
    r"(?:(?:actual|realized|realised|backtest|tested|实测|實測|实际|實際)?\s*"
    r"(?:returns?|profit|win\s*-?rate|winning\s+rate|回报|回報|收益|利润|利潤|胜率|勝率)"
    r"(?:\s*(?:of|at|was|is|reached|[為为達达至约約從从])){0,3}\s*\d+(?:[.,]\d+)?\s*[%％])|"
    r"\b\d+(?:[.,]\d+)?\s*[%％]\s*(?:total\s+)?(?:profit|return)\b|"
    r"\b\d+(?:\s*(?:to|[-–—])\s*\d+)?\s*percent\s+(?:win\s*-?rate|winning\s+rate|return)\b|"
    r"(?:win\s*-?rate|winning\s+rate)\s+(?:of\s+)?\d+(?:\s*(?:to|[-–—])\s*\d+)?\s*percent\b|"
    r"(?:high|very\s+high|extremely\s+high|excellent|strong|超高|极高|極高|很高)"
    r"[^。！？!?；;\n]{0,35}(?:win\s*-?rate|winning\s+rate|胜率|勝率|准确率|準確率)|"
    r"\b(?:backtests?|tests?|the\s+system)\s+(?:produced|generated|showed|yielded)\s+"
    r"returns?\s+(?:of\s+)?\d+(?:[.,]\d+)?\s*[%％]?\s*(?:per\s+year|annually)|"
    r"\b(?:strategy|system|backtest|the\s+account|my\s+account|our\s+account)\b"
    r"[^。！？!?；;\n]{0,65}(?:returned|generated|produced|earned|made|netted|gained)"
    r"[^。！？!?；;\n]{0,35}(?:[$€£]\s?\d[\d,.]*|\d[\d,.]*\s*(?:[%％]|USD|EUR|GBP|dollars?|pips?))|"
    r"\b(?:strategy|system|my\s+account|our\s+account|the\s+account)\b"
    r"[^。！？!?；;\n]{0,60}(?:doubled|tripled|never\s+loses?|cannot\s+lose|can't\s+lose)|"
    r"(?:回测显示|回測顯示|回测结果|回測結果|净利|淨利|净收益|淨收益|账户|帐戶|帳戶|帳户)"
    r"[^。！？!?；;\n]{0,65}(?:\d[\d,.]*\s*(?:万|萬|元|美元|美金|人民币|人民幣|USD|EUR|GBP)|"
    r"(?:从|從)\s*\d[\d,.]*\s*(?:万|萬)?\s*(?:元|美元|美金)?\s*(?:变成|變成|到|增至)\s*\d[\d,.]*\s*(?:万|萬)?\s*(?:元|美元|美金)?)|"
    r"(?:\b(?:this\s+)?(?:system|strategy)\s+(?:never\s+loses?|cannot\s+lose|can't\s+lose)|"
    r"(?:系统|系統|策略).{0,16}(?:从不亏损|從不虧損|从未亏损|從未虧損|稳赚不赔|穩賺不賠))|"
    r"\b(?:actual|realized|realised|reported)\s+returns?\s+"
    r"(?:reached|totaled|totalled|were|of)\s+\d+(?:[.,]\d+)?\s*[%％])", re.I,
)

_QUANTIFIED_RESULT_SPAN = re.compile(
    r"(?:\b(?:the\s+)?(?:strategy|system|author|we|i)\s+)?"
    r"(?:achieved|recorded|posted|delivered|attained|returned|generated|earned|made|reached)\s+"
    r"(?:a\s+)?\d+(?:[.,]\d+)?\s*[%％]\s*(?:win\s*-?rate|winning\s+rate|return|profit|accuracy)|"
    r"\b\d+(?:[.,]\d+)?\s*[%％]\s*(?:的\s*)?(?:win\s*-?rate|winning\s+rate|return|profit|accuracy)|"
    r"(?:我们|我們|作者|本策略|策略)?(?:累计|累計)?(?:获利|獲利|回报|回報|收益|胜率|勝率)"
    r"\s*\d+(?:[.,]\d+)?\s*[%％]", re.I,
)

_REALIZED_OUTCOME = re.compile(
    r"(?:\b(?:hit|reached|took|closed|exited|banked|earned|made|generated|gained|won|lost|"
    r"stopped out|got stopped out|capitalized|profited)\b"
    r"[^。！？!?；;\n]{0,90}(?:target|take.?profit|profit|loss|winner|loser|"
    r"\d+(?:[.,]\d+)?\s*(?:pips?|R\b)|[$€£]\s?\d|\d+\s+out\s+of\s+\d+)|"
    r"\b(?:\d+(?:[.,]\d+)?\s*(?:pips?|R\b)\s+(?:profit|gain|covered|won)|"
    r"(?:a\s+)?1\s*(?:to|:|：)\s*(?:three|3)\s+(?:was\s+)?hit\s+on\s+(?:this\s+)?trade|"
    r"\d+\s+out\s+of\s+\d+\s+(?:winning|losing|winners|losers)|"
    r"(?:six|seven|eight|nine|ten)\s+out\s+of\s+(?:seven|eight|nine|ten)\s+winning\s+trades)|"
    r"(?<![A-Za-z])(?:one|two|three|four|five|six|seven|eight|nine|ten|\d+)\s+(?:wins?|loss(?:es)?|winners|losers)\b|"
    r"(?<!\d)\d+\s*(?:胜|勝)\s*\d+\s*(?:负|負|平|败|敗)|"
    r"(?:作者|作者称|作者稱|author|my|our|we|我方|原作者)[^。！？!?；;\n]{0,60}"
    r"(?:声称|聲稱|称|稱|claimed|claims?|reported|shows?|展示|演示)[^。！？!?；;\n]{0,50}"
    r"(?:获利|獲利|盈利|净赚|淨賺|利润|利潤|回报|回報|收益|止盈|止损|profitable|profit|return)|"
    r"(?:斩获|斬獲|获利|獲利|盈利|净赚|淨賺|赚了|賺了)[^。！？!?；;\n]{0,35}"
    r"(?:\d+(?:[.,]\d+)?\s*(?:[%％]|pips?|points?|R\b|美元|美金|元)|[$€£]\s?\d)|"
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|\d+)\s+(?:trades?\s+)?"
    r"(?:hit|reached|won|lost)\s+(?:the\s+)?(?:target|take.?profit|1\s*(?:to|:|：)\s*3)|"
    r"(?:\d+|两|三|四|五|六|七|八|九|十)(?:笔|筆|个|個)?[^。！？!?；;\n]{0,24}"
    r"(?:命中|达到|達到|触及|觸及).{0,12}(?:止盈|目标|目標|\d\s*[:：]\s*\d|获利|獲利|盈利))", re.I,
)

_PROMOTIONAL = re.compile(
    r"(?:\b(?:extremely|highly|consistently|proven|highly\s+profitable)\s+profitable\b|"
    r"\b(?:makes?|made)\s+(?:consistent\s+)?money\b|\bprofit\s+every\s+day\b|"
    r"\b\d+\s*(?:dollars?|usd|\$)\s+(?:a|per)\s+day\b|"
    r"极其盈利|非常盈利|持续盈利|稳定获利|穩定獲利|每日获利|每日獲利|每日盈利|"
    r"保证盈利|保證盈利|稳赚|穩賺|"
    r"(?:作者|作者称|作者稱|author|author says|author claims)[^。！？!?；;\n]{0,50}"
    r"(?:胜率高|勝率高|高胜率|高勝率|盈利能力强|盈利能力強|profitable|high win.?rate)|"
    r"(?:胜率高|勝率高|高胜率|高勝率)[^。！？!?；;\n]{0,40}(?:策略|系统|系統|方法|strategy|system)|"
    r"(?:获取|獲取|获得|獲得|帶來|带来).{0,20}(?:高胜率|高勝率).{0,30}(?:收益|回报|回報|利润|利潤)|"
    r"(?:gain|generate|earn).{0,20}(?:high\s+win\s*-?rate|highly\s+profitable).{0,30}(?:returns?|profits?|gains?))", re.I,
)

_RESULT_SECTION_HEADING = re.compile(
    r"^\s{0,3}#{1,6}\s*(?:backtest\s+results?|test\s+results?|performance\s+results?|"
    r"回测结果|回測結果|测试结果|測試結果|績效結果|业绩结果|業績結果)\s*#*\s*$", re.I,
)

# In a parameter list these words name a variant. Its *settings* can be
# numeric without reporting a win rate. Keep the text exactly as authored.
_PARAMETER_LABEL = re.compile(
    r"(?:高[勝胜]率|high[-\s]+win[-\s]*rate)(?=\s*(?:原?版(?:本)?|变体|變體|模式|方案|配置|variant|version|mode|preset)"
    r"[^,，、。！？!?；;()（）\n]{0,24}?(?:[(（]\s*)?(?<![a-z0-9_])[a-z_][a-z0-9_]*\s*(?:[<>=]|[≤≥]))", re.I,
)

_CLAIM_RE = re.compile(
    r"(?:" + _ACCURACY.pattern + r"|" + _AGGREGATE.pattern + r"|"
    + _REALIZED_OUTCOME.pattern + r"|" + _PROMOTIONAL.pattern + r")", re.I,
)

# Punctuation is preserved as a separate part, so removing one mixed clause
# does not join two unrelated clauses or damage Markdown/table structure.
_CLAUSE_RE = re.compile(
    r"(……|…|\.\.\.|(?<!\d),(?!\d)|，|(?<=[A-Za-z0-9])\.(?=\s+[A-Za-z])|[。！？!?；;\n]+|"
    r"\s+(?:and|but|while|however)\s+|\s*(?:并且|但是|同时|而且|并)\s*)", re.I,
)
_PAREN_RE = re.compile(r"([（(])([^（）()]*)[）)]")


def _is_hypothetical_math(text: str) -> bool:
    """Keep conditional RR/expectancy arithmetic, not claimed results."""
    if not _HYPOTHETICAL.search(text):
        return False
    return bool(
        re.search(r"(?:1\s*[:：]\s*3|1\s+to\s+3|\bRR\b|risk\s*(?:to|/)\s*reward)", text, re.I)
        and re.search(r"(?:win\s*-?rate|胜率|勝率|\b\d+\s+trades?\b|每\s*\d+\s*(?:笔|筆)|\b\d+\s+out\s+of\s+\d+|\+\s*\d\s*R|数学|數學|expectancy)", text, re.I)
    )


def _is_math_clause(text: str) -> bool:
    return bool(re.search(
        r"(?:win\s*-?rate|胜率|勝率|lose up to|come out on top|"
        r"\d+\s+out\s+of\s+\d+|\b\d+\s+trades?\b|每\s*\d+\s*(?:笔|筆)|expectancy|数学|數學)",
        text, re.I,
    ))


def is_result_claim(text: str) -> bool:
    """Whether *text* asserts historical or promotional strategy performance.

    Market positioning (including COT profit-taking) and conditional 1:3
    expectancy examples are not author performance claims.
    """
    s = _PARAMETER_LABEL.sub("", str(text or "")).strip()
    if not s or _QUESTION.search(s) or _is_hypothetical_math(s):
        return False
    # Exclude only the target/threshold itself from the older prose
    # classifiers. Other results in the same clause still count.
    parts = []
    start = 0
    for left, right, reported in metric_spans(s):
        if reported:
            return True
        parts.append(s[start:left])
        start = right
    if parts:
        s = " ".join([*parts, s[start:]])
    # Closing a portion of a position at a defined target is a management
    # instruction, not a percentage return claim.
    if _PARTIAL_POSITION_RULE.search(s):
        return False
    if _EXECUTION_PROFIT_RULE.search(s):
        return False
    if _PROFIT_PROTECTION_RULE.search(s):
        return False
    # A stated research target/goal for performance is not a claimed result.
    if _TARGET_ONLY.search(s) and not _ACHIEVED.search(s) and not _REALIZED_OUTCOME.search(s) and not _ACCURACY.search(s):
        return False
    # COT reports describe participants' positioning, not the author's result.
    if _COT_MARKET_FACT.search(s) and not _ACCURACY.search(s):
        if (not re.search(r"(?:author|作者|my|our|i\s+(?:made|earned|won|lost|banked)|实盘|實盤).{0,80}(?:trade|profit|loss|获利|盈利|亏损|斩获|止盈|回报)", s, re.I)
                and not _AGGREGATE.search(s) and not _REALIZED_OUTCOME.search(s)):
            return False
    if _CLAIM_RE.search(s):
        return True
    # A pips move is an outcome only when the author links it to a trade or
    # an anticipated method move; a bare market displacement is just price data.
    if re.search(r"\bmore than\s+\d+\s*pips\b|\b\d+\s*pips\s+covered\b", s, re.I):
        return bool(re.search(r"(?:trade|strategy|we wanted|we expected|analysis|\bprofit\b|\bcall\b|实盘|實盤|斩获|斬獲)", s, re.I))
    return False


def _redacted(text: str) -> str:
    leading = len(text) - len(text.lstrip())
    trailing = len(text) - len(text.rstrip())
    end = len(text) - trailing if trailing else len(text)
    return text[:leading] + RESULT_CUT + text[end:]


def _sanitize_chunk(chunk: str, math_context: bool = False) -> str:
    if not chunk:
        return chunk

    # Accuracy claims often span commas ("in my previous analysis ..., exactly
    # what happened ... which I anticipated"). Detect that context before the
    # local comma splitter can separate its evidence from the claim.
    accuracy = _ACCURACY.search(chunk)
    if accuracy and not math_context:
        end = accuracy.end()
        # Some narration states the outcome first and then names the prior
        # call ("exactly what happened ... which I anticipated"). Keep that
        # trailing attribution inside the same redaction.
        later_attribution = re.search(
            r"\banticipated\b|预判|預判|止盈[^。！？!?；;\n]{0,40}(?:颈线|頸線|目标|目標)(?:那样|那樣|这一笔|這一筆)?",
            chunk[end:end + 260], re.I,
        )
        if later_attribution:
            end += later_attribution.end()
        prefix, suffix = chunk[:accuracy.start()], chunk[end:]
        return _sanitize_chunk(prefix, math_context) + RESULT_CUT + _sanitize_chunk(suffix, math_context)

    # Propagate a sentence-level hypothetical context into parenthetical
    # expectancy arithmetic before cleaning parentheses.
    math_context = math_context or _is_hypothetical_math(chunk)

    if not math_context and not _QUESTION.search(chunk):
        spans = list(metric_spans(chunk))
        if spans:
            parts = []
            start = 0
            for left, right, reported in spans:
                replacement = RESULT_CUT if reported else chunk[left:right]
                parts.extend((_sanitize_chunk(chunk[start:left]), replacement))
                start = right
            parts.append(_sanitize_chunk(chunk[start:]))
            return "".join(parts)

    # Keep the concrete method clause around a quantified performance claim.
    # For example, redact "achieved a 75% win rate" while retaining "by trading
    # only after the COT report release"; likewise preserve a Chinese 因为
    # clause after "累計獲利 82%".
    metric_span = _QUANTIFIED_RESULT_SPAN.search(chunk)
    if metric_span and is_result_claim(chunk):
        prefix, suffix = chunk[:metric_span.start()], chunk[metric_span.end():]
        return _sanitize_chunk(prefix, math_context) + RESULT_CUT + _sanitize_chunk(suffix, math_context)

    # Remove a claim isolated in parentheses while retaining the executable
    # rule around it, e.g. “target at 1.4R (live example made 160 pips)”.
    def clean_paren(match: re.Match) -> str:
        left, inner, right = match.group(1), match.group(2), match.group(0)[-1]
        if is_result_claim(inner) and not (math_context and _is_math_clause(inner)):
            return _redacted(inner)
        return left + _sanitize_chunk(inner, math_context or _is_hypothetical_math(inner)) + right

    chunk = _PAREN_RE.sub(clean_paren, chunk)
    partial_rule_context = bool(_PARTIAL_POSITION_RULE.search(chunk))
    execution_profit_context = bool(_EXECUTION_PROFIT_RULE.search(chunk))
    profit_protection_context = bool(_PROFIT_PROTECTION_RULE.search(chunk))
    parts = _CLAUSE_RE.split(chunk)
    if len(parts) == 1:
        return _redacted(chunk) if is_result_claim(chunk) and not (math_context and _is_math_clause(chunk)) else chunk
    out = []
    for part in parts:
        if not part:
            continue
        if _CLAUSE_RE.fullmatch(part):
            out.append(part)
        elif partial_rule_context and _PARTIAL_POSITION_RULE.search(part):
            out.append(part)
        elif execution_profit_context and re.search(r"(?:榨取|获取|獲取|锁定|鎖定|保护|保護|capture|protect|lock\s+in).{0,40}(?:利润|利潤|收益|回报|回報|profits?|gain)", part, re.I):
            out.append(part)
        elif profit_protection_context and re.search(r"(?:提前保护利润|保護利潤|保护利润|protect|lock\s+in).{0,30}(?:利润|利潤|profits?)", part, re.I):
            out.append(part)
        else:
            out.append(_sanitize_chunk(part, math_context))
    return "".join(out)


def scrub(text: str) -> str:
    """Redact result clauses and retain adjacent rules, parameters and facts."""
    if not text:
        return text
    # A manually pasted results section can contain bare labels/numbers (e.g.
    # Equity 12000) that are not classifiable line by line. Replace the
    # section heading in place and continue through nested subheadings until a
    # heading at the same or higher level begins a new section.
    original = str(text)
    lines = original.splitlines(keepends=True)
    filtered = []
    results_level = None
    for line in lines:
        heading = re.match(r"^\s{0,3}(#{1,6})\s+", line)
        if heading and _RESULT_SECTION_HEADING.match(line.rstrip("\r\n")):
            results_level = len(heading.group(1))
            ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            filtered.append(RESULT_CUT + ending)
            continue
        if results_level is not None:
            if heading and len(heading.group(1)) <= results_level:
                results_level = None
            else:
                continue
        filtered.append(line)
    source = "".join(filtered)
    # First split at hard line breaks and sentence stops; keep each separator.
    hard = re.compile(r"(" + re.escape(RESULT_CUT) + r"|[。！？!?；;\n]+|(?<![|\\])\|(?!\|))")
    parts = hard.split(source)
    out = []
    for part in parts:
        if not part:
            continue
        if hard.fullmatch(part):
            out.append(part)
        else:
            out.append(_sanitize_chunk(part))
    # Merge adjacent cuts produced by a run-on list of result clauses.
    result = "".join(out)
    if result == original:
        return text
    result = re.sub(
        r"〔成績宣稱已裁掉〕(?:[ \t]*(?:[,，、]|……|…|\.\.\.|and|but|while|however|并且|但是|同时|而且|并)?[ \t]*〔成績宣稱已裁掉〕)+",
        RESULT_CUT, result, flags=re.I,
    )
    return result
