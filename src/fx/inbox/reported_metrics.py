"""Locate reported trading outcomes without taking the adjacent method with them."""
from __future__ import annotations

import re

# A metric and its number must be connected by a reporting expression. A
# number in a later indicator, variant name, or assignment is not its value.
_NUMBER = r"(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?(?!\d)"
_CURRENCY = r"[$€£¥￥]"
_UNIT = (r"(?:points?|pips?|pts?\.?|dollars?|USD|EUR|GBP|percent|times|x|R)(?![A-Za-z])"
         r"|[%％×倍点點]|[万萬千]?(?:美元|美金|元)")
_PER_TRADE = r"(?:\s*(?:/\s*|per\s+)(?:trade\b|[笔筆單单]))"
_AMOUNT_WITH_UNIT = (rf"(?:[+−-]\s*)?(?:{_CURRENCY}\s*{_NUMBER}\+?(?:\s*(?:{_UNIT}))?"
                     rf"|{_NUMBER}\+?\s*(?:{_UNIT}))\+?")
_AMOUNT = rf"{_AMOUNT_WITH_UNIT}(?:{_PER_TRADE})?"
_VALUE = rf"(?:{_AMOUNT}|[+−-]?{_NUMBER}\+?)"
_WIN_RATE = r"(?:win[-\s]*rate|winning\s+rate|[勝胜]率)"
_RETURN_RATIO = r"(?:收益[／/\s]*回撤比|報酬回撤比|\breturn\s*(?:[/／]|to)\s*(?:drawdown|DD)\b)"

_METRIC = (
    rf"(?:{_WIN_RATE}|{_RETURN_RATIO}"
    r"|[单單每][笔筆](?:交易)?\s*(?:平均(?:利[润潤]|[获獲]利|收益|盈利|盈[亏虧])|均利|均益|利[润潤]|[获獲]利|收益|盈利)"
    r"|平均每[笔筆](?:交易)?(?:[获獲]利|收益|利[润潤]|盈利)?"
    r"|[净淨](?:利[润潤]?|收益)|最大回撤|夏普(?:比率|率)?"
    r"|\b(?:average|avg\.?)\s+(?:(?:net\s+)?(?:profit|gain|return|P&L)(?:\s+per\s+trade)?"
    r"|trade(?:\s+(?:profit|gain|return|P&L))?|per\s+trade)"
    r"|\b(?:(?:net|reali[sz]ed|actual|reported)\s+(?:profits?|gains?|returns?)"
    r"|(?:profit|return)s?\s+per\s+trade|per[- ]trade\s+(?:profit|gain|return)"
    r"|profit\s+factor|(?:Sharpe|Sortino)(?:\s+ratio)?|CAGR|max(?:imum)?\s+(?:draw\s*down|DD))\b)"
)
_CHANGE = (r"(?:\b(?:boost(?:s|ed)?|lift(?:s|ed)?|(?:rais|reduc|increas|improv|doubl|tripl)e[sd]?"
           r"|slash(?:es|ed)?)\s+(?:the\s+)?|[将將])")
_LINK = (
    r"(?:from|to|by|of|at|was|were|is|are|reached|rose|fell|grew|jump(?:s|ed)?|increas(?:es|ed)|improv(?:es|ed)|"
    r"doubled|tripled|baseline(?:'s)?|vs\.?|versus|the|its)\b"
    r"|[從从至到達达為为約约增升超翻了]|高[達达]|基[线線]|放大|增[加長长]|暴增|"
    r"飆升|飙升|躍升|跃升|一[举舉]|推高|直接|竟然|反而|提高|提升|[较較]基[準准线線]"
)
# A sample, period or instrument may appear between the metric and its
# reported value. Require a reporting verb after that description, stopping
# at formula operators and clause boundaries.
_SCOPE_TEXT = r"[^=<>|\[\]()（）,.，、。！？!?；;\n]"
_SCOPE = (rf"(?:\s+(?:in|on|during|over|across|for)\s+{_SCOPE_TEXT}{{1,60}}?\s+"
          rf"(?:is|are|was|were|reached|averaged|stood\s+at|rose\s+to)\b|"
          rf"\s*(?:在|[於于]|[經经]){_SCOPE_TEXT}{{1,40}}?(?:[為为]|[達达]到?|升至|[錄录]得))")
_COMPARISON = rf"(?:\s*(?:{_LINK})){{1,6}}\s*{_VALUE}"
_REPORTED_VALUE = rf"(?:{_SCOPE})?(?:\s*(?:{_LINK})){{0,7}}\s*[:：=]?\s*{_VALUE}(?:{_COMPARISON}){{0,3}}"
_SAMPLE = r"(?:(?<![A-Za-z])OOS(?![A-Za-z])|\bout[- ]of[- ]sample\b|[样樣]本外)(?:中)?"
_SAMPLE_METRIC = rf"{_SAMPLE}\s*(?:results?|returns?|gains?|profits?|P&L|PnL|收益|回[报報]|盈利|[获獲]利|[亏虧][損损])"
_EARNED = (r"(?:\b(?:makes?|made|netted|earned|returned|yielded|gained|generated|produced)\b"
           r"|(?:只|[仅僅]|[净淨])?[赚賺](?:了)?|[获獲]利)")

_REPORTED = re.compile(
    # Metric-value pairs in either order, or an explicitly stated improvement.
    rf"(?:{_SAMPLE}\s*)?(?:{_CHANGE})?{_METRIC}{_REPORTED_VALUE}"
    rf"|(?:\b(?:achieved|recorded|posted|reached)\s+(?:a\s+)?|取得了?\s*)?{_NUMBER}\s*[%％]\+?\s*(?:的\s*)?{_WIN_RATE}"
    rf"|(?<![\d.]){_AMOUNT}\s*{_METRIC}|(?<![\d.]){_NUMBER}\+?\s*{_RETURN_RATIO}"
    rf"|\b(?:doubles?|triples?|boosts?|increases?|improves?|reduces?|slashes?)\s+(?:the\s+)?{_METRIC}"
    rf"|{_METRIC}(?:反而|亦|也)?(?:更[高低小大]|顯著改善|显著改善)"
    rf"|{_METRIC}\s*(?:doubled\b|tripled\b|倍增|(?:翻|增加|放大)了?\s*[一二三四五六七八九十兩两]+\s*倍)"
    # OOS dates and point-denominated stops are ordinary research inputs. A
    # realized verb or a measured OOS value identifies the reported result.
    rf"|(?:{_SAMPLE}\s*)?{_EARNED}\s*{_AMOUNT}"
    rf"|{_SAMPLE_METRIC}(?:{_REPORTED_VALUE}|\s+(?:doubled|tripled)\b)"
    rf"|{_SAMPLE}\s*[:：]?\s*(?=[+−$€£¥￥-]){_AMOUNT}"
    rf"|{_SAMPLE}\s*(?:(?:(?:performance|results?|returns?)\s+)?(?:(?:was|were|remained)\s+)?"
    rf"(?:profitable|positive|negative)\b|(?:表[現现])?(?:仍然?|依[旧舊]|持[续續]|穩定|稳定)?"
    rf"(?:盈利|[获獲]利|[亏虧][損损]))(?:\s*{_AMOUNT})?"
    # A signed result contrasted with a multiple (e.g. baseline exit +48 pts
    # 的 3.45 倍) is distinct from an ATR multiple or an exit threshold.
    rf"|[+−-]\s*{_NUMBER}\s*(?:points?|pips?|pts?|[点點])\s*(?:的|即)\s*{_NUMBER}\s*倍"
    rf"|[单單每][笔筆]\s*(?:[仅僅只]|平均)?\s*{_AMOUNT}"
    rf"|{_AMOUNT_WITH_UNIT}{_PER_TRADE}"
    rf"|{_NUMBER}\s*[%％]\s*annuali[sz]ed\b|\b(?:only\s+)?\d+\s+(?:losing|winning)\s+years?\s+(?:out\s+of|in)\s+\d+\s+years?"
    rf"|\d+\s*[战戰]\s*\d+\s*[胜勝]"
    rf"|\b(?:also\s+)?improved\s+(?:the\s+)?results\b"
    rf"|\b(?:remains?|remained)\s+profitable\b|逆[市勢势](?:盈利|[赚賺][钱錢])"
    rf"|(?:[均皆]?[远遠]超)(?:[点點]差[与與和]滑[点點]|交易)成本", re.I,
)

# Short statistical annotations often omit the metric already reported in the
# preceding clause, e.g. "(shorts $500)" or "(3.4x baseline's +48 points)".
# Consume only an entire annotation made of result labels and numeric values.
_DETAIL = re.compile(
    r"\s*[（(]((?:[\s\d.,，、:：+−\-/％%$€£¥￥×]|"
    r"points?\b|pips?\b|pts?\b|trades?\b|wins?\b|winners?\b|shorts?\b|longs?\b|"
    r"per\b|max(?:imum)?\b|drawdown\b|DD\b|win[- ]rate\b|net\s+profit\b|"
    r"x\b|times\b|baseline(?:'s)?\b|versus\b|vs\b|in\b|"
    r"[点點元倍年筆笔達达空多头頭是的]|基[线線])+)[）)]", re.I,
)
_BASELINE_LABEL = re.compile(r"\s*(?:(?:of\s+)?(?:the\s+|its\s+)?baseline\b|(?:的)?基[準准線线])", re.I)
_INTENDED = re.compile(
    r"(?:\b(?:target|goal|aim|limit|cap|costs?|risk|commission|slippage|spread|if|when|required|minimum)"
    r"(?:\s+(?:the|an?|a|of|for|at|is|to|per\s+trade))?\s*[:：]?|"
    r"\b(?:if|when|once)\s+(?:the|a|my|our)\s+(?:trade|position)(?:\s+has)?|"
    r"(?:[目指][标標]|限制|預算|预算|上限|要求|若|如果|當|当|只要|一旦|每筆風險|每笔风险|成本|[点點]差|滑[点點]|手[续續][费費])"
    r"(?:(?:固定|最多)?[為为是至到按]|最多)?)\s*$", re.I,
)
_SETTING_AFTER = re.compile(
    r"\s*(?:(?:(?:is|as)\s+)?(?:(?:the|a|our)\s+)?(?:target|goal|risk|commission|costs?|slippage|stop[- ]loss)\b|"
    r"(?:[為为]|作[為为])[目指][标標]|的?(?:[風风][險险]|成本|止[損损盈]|手[续續][费費])|"
    r"(?:[時时後后]|便|即|就)(?:立即)?(?:平[倉仓]|出[場场]|止盈))", re.I,
)
_SIZING_UNIT = re.compile(r"\s*(?:ATR\b|[A-Z][A-Za-z_0-9]*\s*\(|risk\b|[風风][險险]|[倉仓]位)")
_MULTIPLE = re.compile(r"(?:[x×倍]|times)\s*$", re.I)


def metric_spans(text: str):
    """Yield (start, end, reported), distinguishing evidence from settings."""
    end = 0
    for match in _REPORTED.finditer(text):
        if match.start() < end:
            continue
        end = match.end()
        if (_INTENDED.search(text[max(0, match.start() - 70):match.start()]) or _SETTING_AFTER.match(text, end)
                or (_MULTIPLE.search(match[0]) and _SIZING_UNIT.match(text, end))):
            yield match.start(), end, False
            continue
        baseline = _BASELINE_LABEL.match(text, end)
        detail = _DETAIL.match(text, baseline.end() if baseline else end)
        if detail and any(ch.isdigit() for ch in detail[1]):
            end = detail.end()
        yield match.start(), end, True
