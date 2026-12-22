import re

from fx.inbox.claims import RESULT_CUT, is_result_claim, scrub
from fx.inbox.render import render_source


def test_claim_classifier_handles_historical_metrics_promotions_and_accuracy():
    assert is_result_claim("this strategy hits somewhere around a 55 to a 60 percent win rate")
    assert is_result_claim("six out of seven winning trades in the EUR/USD setup")
    assert is_result_claim("the 4hour chart 6,047% total profit... maximum draw down $18.5%")
    assert is_result_claim("previous analysis was 100% accurate and all five calls came true")
    assert is_result_claim("this is an extremely profitable strategy")


def test_classifier_keeps_cot_market_data_rules_and_hypothetical_expectancy():
    assert not is_result_claim("EUR COT net positions rose from 139k to 165k")
    assert not is_result_claim("Set the target at 1:3 risk reward")
    assert not is_result_claim("A 72% win rate is our target.")
    assert not is_result_claim("目標勝率為72%，尚未經過回測驗證。")
    assert not is_result_claim(
        "with a 1 to 3 risk reward, lose up to 7 trades out of 10 and still come out on top "
        "with a +2% profit as a mathematical expectancy example"
    )
    assert not is_result_claim("Can the strategy improve its win rate?")


def test_scrub_removes_e007_metrics_but_keeps_nonclaim_text_exactly():
    e007 = "now here's where it gets interesting the 4hour chart 6,047% total profit... maximum draw down $18.5%"
    assert scrub(e007) == RESULT_CUT
    baseline = "  Set target=1:3; COT net positions 139k to 165k.\n"
    assert scrub(baseline) == baseline


def test_scrub_keeps_mixed_entry_and_exit_rules_and_rr_math():
    text = (
        "在收盘上穿 SMA(50) 买入，其实测回报72%。目标设为1:3。"
        "两笔回踩交易命中1:3止盈，并给出30%胜率+1:3盈亏比的数学推演。"
    )
    result = scrub(text)
    assert "在收盘上穿 SMA(50) 买入" in result
    assert "目标设为1:3。" in result
    assert "30%胜率+1:3盈亏比的数学推演" in result
    assert "72%" not in result
    assert "两笔回踩交易命中1:3止盈" not in result
    assert result.count(RESULT_CUT) == 2


def test_scrub_preserves_cot_and_removes_linked_300_pip_outcome():
    cot = "EUR COT净多从139k升至165k，AUD净空从-27k扩大到-44k。"
    assert scrub(cot) == cot
    move = "more than 300 Pips covered to the upside the reason for which we wanted that move"
    assert scrub(move) == RESULT_CUT


def test_scrub_splits_english_sentences_and_catches_unquantified_claims():
    text = "Close above SMA(50) to buy. The author made $4,000 on this trade."
    result = scrub(text)
    assert result.startswith("Close above SMA(50) to buy.")
    assert "$4,000" not in result
    lower_case_next = scrub("Close above SMA(50) to buy. the author made $4,000 on this trade.")
    assert lower_case_next.startswith("Close above SMA(50) to buy.")
    assert "$4,000" not in lower_case_next
    assert is_result_claim("依 SMA(50) 上穿進場，作者稱勝率高，但沒有提供交易紀錄。")
    assert "依 SMA(50) 上穿進場" in scrub("依 SMA(50) 上穿進場，作者稱勝率高，但沒有提供交易紀錄。")
    assert "勝率高" not in scrub("依 SMA(50) 上穿進場，作者稱勝率高，但沒有提供交易紀錄。")
    text = "Move the stop to break even. Backtests produced returns of 26% per year."
    result = scrub(text)
    assert result.startswith("Move the stop to break even.")
    assert "26%" not in result


def test_scrub_removes_manual_backtest_section_until_next_heading():
    text = "# Report\nIntro\n## Backtest results\nEquity 12000\n### Monthly detail\nProfit 300\n## Risk\nSize one percent.\n"
    result = scrub(text)
    assert "Equity 12000" not in result
    assert "Backtest results" not in result
    assert "Monthly detail" not in result
    assert result.index(RESULT_CUT) > result.index("Intro")
    assert result.index(RESULT_CUT) < result.index("## Risk")
    assert "# Risk" in result
    assert "Size one percent." in result
    assert RESULT_CUT in result


def test_classifier_catches_author_performance_and_realized_trade_claims():
    claims = [
        "The strategy returned 35% last year.",
        "Using this system I doubled my account in six weeks.",
        "This system never loses.",
        "回测显示，三年净利为 15 万美元。",
        "我的帐戶從 1 萬美元變成 3 萬美元。",
    ]
    assert all(is_result_claim(s) for s in claims)
    assert all(RESULT_CUT in scrub(s) for s in claims)
    assert "35%" not in scrub("The strategy returned 35% last year.")
    mixed = "I expect a return of 5%, actual returns reached 25%."
    out = scrub(mixed)
    assert "I expect a return of 5%" in out
    assert "actual returns reached 25%" not in out


def test_scrub_catches_backtest_percent_accuracy_and_trade_hit_without_losing_rules():
    s = "in today's video a trend following system has generated 2,864% over 25 years"
    assert "2,864%" not in scrub(s)
    s = "6 days ago in my previous analysis I explained all reasons, exactly what happened: the stop hunt which I anticipated."
    assert "previous analysis" not in scrub(s)
    s = "Close above SMA(50) to buy; you can see a 1 to three was hit on this trade."
    out = scrub(s)
    assert "Close above SMA(50) to buy" in out
    assert "was hit on this trade" not in out


def test_negative_controls_keep_market_precision_and_partial_close_rules():
    pullback = "Price made a precise retracement to the monthly 0.382 level."
    assert scrub(pullback) == pullback
    partial = "在采用 I01 规则入场并到达 2R 止盈位时，平仓 50% 利润，并将剩余仓位推保本。"
    assert not is_result_claim(partial)
    assert scrub(partial) == partial
    assert scrub("2R 止盈位时，平仓 50% 利润，并将剩余仓位推保本。") == "2R 止盈位时，平仓 50% 利润，并将剩余仓位推保本。"
    assert scrub("平仓 50% 利润") == "平仓 50% 利润"
    tail_rule = "依靠 MACD 再次发生反向交叉作为最终的出局信号以榨取长尾利润。"
    assert scrub(tail_rule) == tail_rule
    assert not is_result_claim("精准回撤至月线 0.382 支撑后等待进场。")
    assert is_result_claim("Our strategy was 100% accurate in the backtest.")
    assert is_result_claim("取得了 82% 的胜率")
    assert not is_result_claim("以 82% 的胜率为目标")
    assert scrub("取得了 82% 的胜率") == RESULT_CUT
    assert scrub("以 82% 的胜率为目标") == "以 82% 的胜率为目标"
    safe_rules = [
        "RSI 下穿時平倉鎖定利潤。",
        "到達2R即止盈出场。",
        "止盈价格设为2倍风险回报。",
        "根据剩余仓位浮动利润设置出场。",
        "理论收益按1:3风险回报计算。",
        "核心逻辑使得在趋势中途即使均线未死叉也能提前保护利润。",
    ]
    assert all(not is_result_claim(s) and scrub(s) == s for s in safe_rules)


def test_promotional_high_win_claim_and_hypothetical_rr_with_realized_followup():
    promo = "等待 MACD 顺势交叉确认，可获取高胜率波段收益。"
    assert is_result_claim(promo)
    assert "获取高胜率波段收益" not in scrub(promo)
    hypothetical = "以1:3盈亏比，即使胜率仅30%仍可每10笔净赚+2%；本次实盘实际获得+8%收益。"
    result = scrub(hypothetical)
    assert "即使胜率仅30%仍可每10笔净赚+2%" in result
    assert "实际获得+8%收益" not in result
    bracketed = "将止盈设为固定 1:3 风险回报比（即使胜率仅30%仍可每10笔净赚+2%）。"
    assert scrub(bracketed) == bracketed
    unparenthesized = "即使胜率仅30%，按 1:3 仍可每10笔净赚+2%。"
    assert scrub(unparenthesized) == unparenthesized


def test_prior_author_take_profit_is_removed_without_removing_market_fact():
    text = (
        "COT shows GBP and AUD positioning both weakened; the ranging market allows only W and M setups "
        "(正如作者此前在 GBP/AUD 日线箱体下沿打印出日线M形态时带学员做多精准止盈于日线M颈线那样；"
        "若箱体内未出现新的W或M形态则保持空仓观望)。"
    )
    result = scrub(text)
    assert "COT shows GBP and AUD positioning both weakened" in result
    assert "作者此前" not in result
    assert "精准止盈" not in result
    assert "保持空仓观望" in result


def test_cot_linked_win_rate_and_cumulative_profit_keep_entry_conditions():
    english = "This strategy achieved a 75% win rate by trading only after the COT report release."
    english_result = scrub(english)
    assert "75%" not in english_result
    assert "by trading only after the COT report release" in english_result

    chinese = "我們累計獲利 82% 是因為每次入場前都必須確認 COT 淨持倉。"
    chinese_result = scrub(chinese)
    assert "82%" not in chinese_result
    assert "是因為每次入場前都必須確認 COT 淨持倉" in chinese_result


def test_render_scrubs_title_core_rules_evidence_ai_and_parent_tables():
    parent = {
        "ideas": [{"id": "I01", "name": "Parent", "rules": [
            {"id": "R01", "stage": "exit", "content": "Use 1:3 as the target; the live trade made 400 pips.",
             "level": "明确", "evidence": "E001"},
        ]}],
        "material": {"视频标题": "Backtest with 80% Win Rate", "上传者发布者": "Author"},
        "evidence": [{"id": "E001", "modality": "transcript", "pos": "00:01:00",
                       "quote": "Entry on close above SMA(50), then 6,047% total profit and 18.5% drawdown.",
                       "limit": "unverified"}],
    }
    idea = {
        "id": "I02", "type": "variant", "parent": "I01", "name": "Child",
        "core": {"一句话假设": "Buy on close above SMA(50), with 72% return in tests.",
                 "可检验问题": "Would target 1:3 improve expectancy?"},
        "rules": [{"id": "R02", "stage": "entry", "content": "Close above SMA(50) to buy; target 1:3.",
                   "level": "明确", "evidence": "E001"}],
        "questions": [], "extra": [], "hypotheses": [],
        "handoff": {"原作者声称／演示结果": "six out of seven winners and 400 pips"},
    }
    rendered = render_source(parent, idea, video_id="vid", url="https://example.test", version="2",
                             fingerprint="abcdef0123456789")
    assert "〔成績宣稱已裁掉〕" in rendered
    assert "Backtest with 80% Win Rate" not in rendered
    assert "72% return" not in rendered
    assert "6,047% total profit" not in rendered
    assert "18.5% drawdown" not in rendered
    assert "six out of seven winners" not in rendered
    assert "Close above SMA(50) to buy; target 1:3." in rendered
    assert "Use 1:3 as the target" in rendered


def test_parameter_labels_and_function_arguments_survive_mixed_performance_text():
    rule = ("CountIf(LHLL, N) >= k（高胜率原版取 N = 3, k = 3；"
            "高样本+体制过滤版取 N = 2, k = 1）")
    assert scrub(rule) == rule
    assert not is_result_claim(rule)
    english = "CountIf(HigherHigh, lookback) >= min_count (high win-rate variant: lookback = 5, min_count = 2)"
    assert scrub(english) == english
    assert not is_result_claim(english)
    mixed = f"| R02 | {rule}，样本外净利达基线 3.4 倍 | 明确 | E002 |"
    assert scrub(mixed) == f"| R02 | {rule}，{RESULT_CUT} | 明确 | E002 |"


def test_per_trade_results_comparisons_and_oos_are_redacted_in_both_languages():
    pairs = [
        ("模式A的 12根延迟首次浮盈退出", "将单笔平均利润从 9.6点 放大 3.7倍 至 35.7点"),
        ("模式B", "单笔均利高达 $900（2024年达 $3,240/笔）"),
        ("3-of-3 原版", "單筆均利 $870（空頭 $500）"),
        ("RSI(2) > 70 退出", "只赚 731点（单笔仅 9.6点）"),
        ("Close > High[1]", " makes 588 points (79 trades, 7.4 pts/trade, -327 pts max DD)"),
        ("D = 12", " increases average trade by 3.7x to 35.7 points"),
        ("OpenPositionProfit > 0", " — triples net profit to 2,100+ points"),
        ("CloseD(1) < OpenD(1)", " lifts Return / Drawdown to 10.0+"),
        ("use RSI(2) > 70", "; OOS makes +166 points (3.4x baseline's +48 points)"),
        ("RSI(2) > 70 退出", "，样本外中净赚 +166点（是基线 +48点 的 3.45 倍）"),
        ("對照 RSI>70 退出", " +48點 的 3.45 倍！"),
        ("buy next bar open", ", 100% win rate (14/14 trades, +$45,000)"),
        ("N = 5", "，单笔交易平均盈利跃升至 26.1 點"),
        ("D = 12", "，最大回撤反而更小（-270点 vs -281点）"),
        ("Use a 20-bar entry", "; average trade profit jumped from $1.20 to $4.44"),
        ("N = 3", "，淨利翻了三倍"),
        ("Buy at the open", "; out-of-sample gains tripled to $45,000"),
        ("Use RSI(2)", "; OOS net profit was 3x the baseline ($60 vs $20)"),
        ("Use SMA(40)", "; profit factor in the daily EURUSD test was 2.4"),
        ("N = 3", "，單筆均利在樣本外達到 57點"),
        ("多單於收盤出場", "，樣本外依舊盈利"),
        ("D = 12", "; out-of-sample performance remained positive"),
    ]
    for rule, performance in pairs:
        mixed = rule + performance
        result = scrub(mixed)
        assert rule in result and RESULT_CUT in result, (mixed, result)
        for number in re.findall(r"[+\-$]?\d[\d,.]*", performance):
            assert number not in result[len(rule):], (mixed, result)
        assert scrub(result) == result


def test_reporting_units_remain_intact_in_execution_and_research_design():
    for rule in (
        "前 50% 仓位当 RSI(2) > 70 或浮盈达到 30点 / 0.5×ATR 时退出；其余持仓 12 根K线。",
        "Minimum profit threshold of 30 points on First Profitable Close; hold if OpenPositionProfit > 0.",
        "用 2 倍 ATR 设止损；预留 2020—2021 年作样本外，另设点差与滑点每笔 $3。",
        "Use 200-point stops, reserve 20% of bars for out-of-sample (OOS), and cap costs at $5/trade.",
        "Sample split: OOS 20% of bars. Stop if max drawdown is 4%.",
        "使用胜率过滤 k=3，N=5。若勝率為 60% 才進場。",
        "If win rate is 70% we buy. Set profit target to 3 × ATR(14).",
        "每筆 20點 止損；手續費按 $3/筆，次根開盤只要賺 1 點就平倉。",
        "Exit if the trade makes 15 pips; risk $25/trade.",
        "只在本筆獲利 30 點時平倉。",
    ):
        assert scrub(rule) == rule
