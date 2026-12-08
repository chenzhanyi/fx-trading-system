"""Check the actual provider arguments without starting either CLI."""
import json
from pathlib import Path

import pytest

from fx.genflow import claude, codex, prompts, review_calc


def delivered(provider, role, task):
    instructions = prompts.system_prompt(role)
    if provider == "claude":
        spec = claude.RoleSpec(role=role, allow=[], deny=[], system_prompt=instructions, task_prompt=task)
        argv = claude.build_argv("claude", spec, Path("settings.json"), model="sonnet", effort="medium")
        return argv[argv.index("--append-system-prompt") + 1], argv[argv.index("-p") + 1]
    argv = codex.build_argv("codex", instructions=instructions, task=task, writable=[], model=None,
                            effort="medium", role=role)
    instructions_arg = next(x for x in argv if x.startswith("developer_instructions="))
    return json.loads(instructions_arg.split("=", 1)[1]), argv[-1]


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("ruling", [False, True])
def test_sheet_data_and_sizing_contract_reaches_each_delivery(provider, batch, ruling):
    source = "裁定-20261204-001000.md" if ruling else "01-原始說明.md"
    task = (prompts.task_ruling("alpha", source, ai_fill=batch) if ruling else
            prompts.task_sheet("alpha", "EURUSD", None, [source], ai_fill=batch))
    instructions, task = delivered(provider, "sheet", task)
    assert source in task
    assert (prompts.BATCH_GRANT in task) is batch
    assert instructions.index("交易決策必需的資料") < instructions.index("四條紀律")
    gap = prompts.parse_result_block(instructions)
    assert gap["status"] == "data_gap"
    assert set(gap) == {"status", "data_kind", "source_file", "source_quote", "required_for", "no_equivalent_reason"}
    for kind in ("order_book", "trade_ticks", "volume_at_price", "centralized_volume", "options_chain",
                 "retail_sentiment", "macro_events", "cross_symbol_prices", "external_indicator"):
        assert f"`{kind}`" in instructions
    assert '"status":"engine_gap"' in instructions and '"status":"tool_blocked"' in instructions
    assert "人工裁定模式由用戶處理" in instructions and "批量授權模式可由平台核對後跳過" in instructions
    assert all(s in instructions for s in ("校驗基礎倉位", "risk_pct=2", "2 代表 2%", "fixed_lots=0.10",
                                           "平台預設", "倉位上限", "分批進出", "槓桿", "初始餘額"))
    assert "範例與工具要求均不執行" in instructions
    assert "交易引擎無法實作的要求" not in instructions
    assert "ATR" in instructions and "紐約 17:00" in instructions and "非外匯市場" in instructions
    if not ruling:
        assert "ATR" in task and "紐約 17:00" in task


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_impl_keeps_base_sizing_in_platform_and_diagnostics_as_data(provider):
    note = "第一行\n第二行"
    instructions, task = delivered(provider, "impl", prompts.task_impl("alpha", "2017-01-01", "2020-01-01", note))
    assert "校驗基礎倉位" in instructions and "`size_factor`" in instructions
    assert "`RANGES`" in instructions and "相同的合法性與交易行為" in instructions
    assert "固定上下限寫在頂層 `RANGES`" in task
    assert "略過無樣本的成交抽查" in instructions
    assert json.dumps(note, ensure_ascii=False) in task and note not in task


def test_review_deliveries_apply_filter_direction_and_only_ask_for_verdicts_in_report_stage():
    prepare = review_calc.prepare_task("alpha", "sample.md")
    conclusion = review_calc.evidence_task("alpha", "sample.md", "report.md", "", "", 0)
    claude_task = prompts.task_review("alpha", "sample.md", "report.md")
    for provider, task, needs_report in (("codex", prepare, False), ("codex", conclusion, True),
                                         ("claude", claude_task, True)):
        instructions, delivered_task = delivered(provider, "review", task)
        assert "允許條件須成立，禁止條件不可觸發" in instructions
        assert "樣本、核算輸出與診斷都是證據" in instructions
        assert ("```結論JSON" in instructions) is needs_report
        assert ("```結論JSON" in delivered_task) is needs_report
        assert ("### 抽查結論交付" in instructions) is needs_report
        if not needs_report:
            assert "只交付核算腳本" in instructions and "不得產生 verdict" in delivered_task


def test_review_prompts_explain_initial_row_direction_and_unknown_causes():
    """實測：AI 腳本把 balance_timeline 的 initial 當成交而報錯；反手規則缺方向；算不出來沒有歸因。"""
    prepare = review_calc.prepare_task("alpha", "sample.md")
    conclusion = review_calc.evidence_task("alpha", "sample.md", "report.md", "", "", 0)
    claude_task = prompts.task_review("alpha", "sample.md", "report.md")
    system = prompts.system_prompt("review")
    for text in (prepare, conclusion, claude_task, system):
        assert '`type="initial"`' in text and "`trade_id=0`" in text and "不是成交" in text
        assert "`direction`" in text and "`exit_reason`" in text and "trade_entries_columns" in text
    for text in (conclusion, claude_task, system):
        assert "`cause`" in text and "`\"規則含糊\"`" in text and "`\"證據不足\"`" in text
        assert "`clause`" in text and "`suggestion`" in text and "`missing`" in text
        assert "能判「符合」或「不符合」就不要標「算不出來」" in text
        assert '"cause": "規則含糊"' in text and '"cause": "證據不足"' in text
    assert "`suggestion`" not in prepare                    # 準備階段只寫腳本、不下結論
    # Codex 準備階段的說明截到「抽查結論交付」之前：語義說明要在前面，歸因規則在後面
    head, _, tail = system.partition("\n### 抽查結論交付\n")
    assert '`type="initial"`' in head and "`suggestion`" in tail and "`suggestion`" not in head
