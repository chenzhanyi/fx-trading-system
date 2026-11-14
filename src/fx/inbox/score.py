"""可轉換度初評：不花額度、純規則、可解釋。分數只用來排序，不代表思路好壞，更不代表能不能賺錢。

`assess(packet, idea, lexicon)` 返回 0–100 的分數、組成分數的每一項（名稱、得分、滿分、依據）和標籤。

加分項（滿分 100）：
1. 規則明確率（35）：原作者規則表裡「明确」記 1 條、「部分定义」記半條、「未定义」「冲突」記 0，
   除以規則總條數，乘 35 取整。沒有規則表 ⟹ 0。
2. 三要素（30）：入場、止損、出場各 10。按規則表的「環節」欄認：環節含「入场」或「触发」算入場，含「止损」算止損，
   含「目标」「退出」「出场」「止盈」算出場；該環節至少一條的定義程度是「明确」或「部分定义」才算有。
3. 未定義問題（15）：15 − 5 × 問題表條數，最低 0。
4. 品種（20）：「方法適用品種」「視頻演示品種」提到外匯貨幣對或黃金 ⟹ 20；什麼都沒說清 ⟹ 10；
   只提到股票、指數、加密貨幣等別的市場 ⟹ 0。

扣分項：
5. 需要畫面（−10）：材料寫明畫面未讀取，而規則或問題的文字又依賴畫面（畫線、看圖、目視等，詞表可配）。
6. 主觀成分重（−5）：規則裡出現主觀用語（感覺、經驗、酌情等，詞表可配）至少兩處，或未定義與衝突的規則佔四成以上。
7. 引擎缺能力（每項 −10，最多 −30）：規則、核心想法、FX 能力與數據條件裡出現引擎做不到的能力的關鍵詞
   （多品種/相關性、基本面/新聞、訂單流、成交量分佈、期權、網格、馬丁、加倉、同時多筆；詞表在 settings.yaml 的
   inbox.engine_gaps 可改）。關鍵詞前面幾個字裡有「不」「无需」「无」這類否定時不算。

總分 = 加分 + 扣分，夾在 0–100。另有只做標記、不計分的標籤：三要素齊、解析不完整、沒有視頻 ID。
"""
from __future__ import annotations

import re

DEFAULT_LEXICON = {
    "engine_gaps": {
        "多品種/相關性": ["多品种", "跨品种", "相关性", "相关货币", "货币篮子", "美元指数", "DXY", "SMT", "其他品种", "另一个品种"],
        "基本面/新聞": ["基本面", "新闻", "财经日历", "经济日历", "非农", "NFP", "CPI", "FOMC", "利率决议", "央行", "COT", "CFTC", "持仓报告", "数据公布"],
        "訂單流": ["订单流", "order flow", "orderflow", "footprint", "足迹图", "盘口", "逐笔成交", "DOM"],
        "成交量分佈": ["成交量分布", "volume profile", "VPOC", "POC", "VAH", "VAL", "成交量轮廓"],
        "期權": ["期权", "options", "gamma"],
        "網格": ["网格", "grid"],
        "馬丁": ["马丁", "martingale", "倍投", "加倍下注"],
        "加倉": ["加仓", "金字塔", "分批建仓", "分批入场", "scale in", "scaling in", "pyramid", "补仓"],
        "同時多筆": ["同时持有", "多笔持仓", "同时多单", "同时开多笔", "对冲仓", "对冲单", "锁仓", "hedging", "多个仓位"],
    },
    "visual": ["画面", "画线", "画出", "手动画", "手绘", "目视", "肉眼", "看图", "截图", "图中"],
    "subjective": ["主观", "感觉", "经验", "盘感", "灵活", "自行判断", "酌情", "视情况", "看情况", "discretion", "自由裁量"],
}

FX_PAIR_RE = re.compile(r"(?<![A-Za-z])(EUR|GBP|USD|JPY|AUD|NZD|CAD|CHF)\s*[/／]?\s*(EUR|GBP|USD|JPY|AUD|NZD|CAD|CHF)(?![A-Za-z])", re.I)
FX_WORD_RE = re.compile(r"外汇|货币对|forex|(?<![A-Za-z])FX(?![A-Za-z])|欧元|英镑|日元|澳元", re.I)
GOLD_RE = re.compile(r"黄金|XAU|(?<![A-Za-z])gold(?![A-Za-z])", re.I)
OTHER_RE = re.compile(r"股票|个股|美股|stocks?|加密|crypto|比特币|BTC|ETH|指数|标普|S&P|(?<![A-Za-z])(ES|NQ|SPX|US30|NAS100)(?![A-Za-z])|纳指|NASDAQ|道琼斯|期货", re.I)
NEG_RE = re.compile(r"(不|无需|无|没有|非|未)[^，。；,;]{0,3}$")

ENTRY_KEYS, STOP_KEYS, EXIT_KEYS = ("入场", "触发"), ("止损",), ("目标", "退出", "出场", "止盈")


def merge_lexicon(cfg: dict | None) -> dict:
    lex = {k: (dict(v) if isinstance(v, dict) else list(v)) for k, v in DEFAULT_LEXICON.items()}
    for k, v in (cfg or {}).items():
        if k in lex and isinstance(v, type(lex[k])):
            lex[k] = v
    return lex


def _hits(text: str, words: list[str]) -> list[str]:
    out = []
    low = text.lower()
    for w in words:
        wl = w.lower()
        ascii_word = re.fullmatch(r"[a-z0-9 &]+", wl) is not None
        for m in re.finditer(re.escape(wl), low):
            if ascii_word and ((m.start() > 0 and low[m.start() - 1].isalnum()) or
                               (m.end() < len(low) and low[m.end()].isalnum())):
                continue
            if NEG_RE.search(text[max(0, m.start() - 6):m.start()]):
                continue
            out.append(w)
            break
    return out


def instrument_class(text: str) -> str:
    """fx / gold / other / unknown（外匯或黃金優先：同時提到別的市場仍算可轉換）。"""
    fx = bool(FX_PAIR_RE.search(text) or FX_WORD_RE.search(text))
    gold = bool(GOLD_RE.search(text))
    if gold and not fx:
        return "gold"
    if fx or gold:
        return "fx"
    if OTHER_RE.search(text):
        return "other"
    return "unknown"


def symbol_for(idea: dict) -> str:
    """導入品種：「方法適用品種」明確提到黃金 ⟹ XAUUSD，否則 EURUSD。"""
    return "XAUUSD" if GOLD_RE.search((idea.get("core") or {}).get("方法适用品种", "") or "") else "EURUSD"


def assess(pk: dict, idea: dict, lexicon: dict | None = None) -> dict:
    from .packet import level_of
    lex = lexicon or DEFAULT_LEXICON
    rules = idea.get("rules") or []
    core = idea.get("core") or {}
    mat = pk.get("material") or {}
    parts, tags = [], []

    n = len(rules)
    lv = [level_of(r.get("level", "")) for r in rules]
    n_clear, n_part = lv.count("clear"), lv.count("partial")
    n_undef = lv.count("undefined") + lv.count("conflict")
    ratio = (n_clear + 0.5 * n_part) / n if n else 0.0
    parts.append({"key": "clarity", "name": "規則明確率", "points": round(35 * ratio), "max": 35,
                  "detail": f"{n} 條規則：明確 {n_clear}、部分定義 {n_part}、未定義或衝突 {n_undef}" if n else "沒有原作者規則表"})

    def has(keys):
        return any(any(k in (r.get("stage") or "") for k in keys) and level_of(r.get("level", "")) in ("clear", "partial")
                   for r in rules)
    e, s, x = has(ENTRY_KEYS), has(STOP_KEYS), has(EXIT_KEYS)
    got = [name for name, ok in (("入場", e), ("止損", s), ("出場", x)) if ok]
    lack = [name for name, ok in (("入場", e), ("止損", s), ("出場", x)) if not ok]
    parts.append({"key": "elements", "name": "三要素", "points": 10 * len(got), "max": 30,
                  "detail": ("有" + "、".join(got) if got else "三樣都沒有") + ("；缺" + "、".join(lack) if lack else "")})
    if not lack:
        tags.append("三要素齊")

    nq = len(idea.get("questions") or [])
    parts.append({"key": "questions", "name": "未定義問題", "points": max(0, 15 - 5 * nq), "max": 15,
                  "detail": f"問題表 {nq} 條"})

    sym_text = " ".join([core.get("方法适用品种", ""), core.get("视频演示品种", "")])
    ic = instrument_class(sym_text)
    pts = {"fx": 20, "gold": 20, "unknown": 10, "other": 0}[ic]
    parts.append({"key": "instrument", "name": "品種", "points": pts, "max": 20,
                  "detail": {"fx": "提到外匯", "gold": "提到黃金", "unknown": "沒說清楚適用品種", "other": "只提到外匯、黃金以外的市場"}[ic]})
    if ic == "other":
        tags.append("非外匯品種")
    elif ic == "unknown":
        tags.append("品種未定")

    rule_text = "\n".join((r.get("content") or "") for r in rules)
    q_text = "\n".join((q.get("gap") or "") + " " + (q.get("impact") or "") for q in idea.get("questions") or [])
    pic = (mat.get("画面读取") or "") + " " + (mat.get("覆盖限制") or "")
    pic_unread = ("未读取" in pic or "未读画面" in pic or "未读取画面" in pic) and "已读取" not in (mat.get("画面读取") or "")
    vis = _hits(rule_text + "\n" + q_text, lex["visual"])
    if pic_unread and vis:
        parts.append({"key": "visual", "name": "需要畫面", "points": -10, "max": 0,
                      "detail": "畫面未讀取，而規則或問題提到：" + "、".join(vis[:5])})
        tags.append("需要畫面")

    subj = _hits(rule_text, lex["subjective"])
    if len(subj) >= 2 or (n and n_undef / n >= 0.4):
        parts.append({"key": "subjective", "name": "主觀成分重", "points": -5, "max": 0,
                      "detail": ("主觀用語：" + "、".join(subj[:5]) if len(subj) >= 2 else "") +
                                ("；" if len(subj) >= 2 and n and n_undef / n >= 0.4 else "") +
                                (f"未定義或衝突 {n_undef}/{n} 條" if n and n_undef / n >= 0.4 else "")})
        tags.append("主觀成分重")

    gap_text = "\n".join([rule_text, core.get("核心逻辑", ""), core.get("一句话假设", ""), core.get("周期及用途", ""),
                          (idea.get("handoff") or {}).get("FX能力与数据条件", "")])
    gaps = []
    for cap, words in (lex.get("engine_gaps") or {}).items():
        h = _hits(gap_text, words)
        if h:
            gaps.append((cap, h))
    if gaps:
        parts.append({"key": "engine_gap", "name": "引擎缺能力", "points": -min(30, 10 * len(gaps)), "max": 0,
                      "detail": "；".join(f"{c}（{'、'.join(h[:3])}）" for c, h in gaps)})
        tags += [f"引擎缺能力：{c}" for c, _ in gaps]

    total = max(0, min(100, sum(p["points"] for p in parts)))
    return {"score": total, "parts": parts, "tags": tags, "instrument": ic,
            "rules": {"total": n, "clear": n_clear, "partial": n_part, "undefined": lv.count("undefined"),
                      "conflict": lv.count("conflict"), "unknown": lv.count("unknown")},
            "elements": {"entry": e, "stop": s, "exit": x}}
