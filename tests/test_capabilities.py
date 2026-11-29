import json
import inspect

import pandas as pd
import pytest

import fx.indicators as indicators
from fx.backtest import strategy
from fx.stratgen.freeze import deps_sha256
from fx.external.capabilities import capability_catalog
from fx.external.precheck import precheck_rule, render_rule_draft
from fx.backtest import Close, Open, PlaceOrder, Sizing, run_backtest
from conftest import SPEC, SYNTH_SEGMENTS


def test_catalog_tracks_deps_and_actual_local_contracts():
    catalog = capability_catalog()
    assert catalog["schema"] == "engine_capabilities_v1"
    assert catalog["deps_combined"] == deps_sha256()["combined"]
    expected = {name: str(inspect.signature(fn)) for name, fn in inspect.getmembers(indicators, inspect.isfunction)
                if not name.startswith("_")}
    assert catalog["indicators"] == expected
    assert catalog["engine"]["actions"]["Open"]["fields"] == list(strategy.Open.__dataclass_fields__)
    # 本機引擎只宣稱絕對止損止盈；相對距離屬 fx-next 相容後端，兩者分開描述
    assert catalog["engine"]["required_entry_fields"]["Open"] == ["direction", "stop"]
    assert "entry_field_modes" not in catalog["engine"]
    assert "stop_distance" not in json.dumps(catalog["engine"])
    assert "stop_distance" not in strategy.Open.__dataclass_fields__
    fx_next = catalog["fx_next_backend"]
    assert fx_next["backend"] == "fx-next" and fx_next["not_for_local_strategy_generation"] is True
    assert fx_next["entry_action"] == "RelativeOpen"
    assert fx_next["entry_fields"] == {"required": ["direction", "stop_distance"],
                                       "optional": ["target_distance", "indicators", "size_factor"],
                                       "units": "price", "anchor": "actual_fill"}
    from fx.external.fx_next_fill import RelativeOpen
    assert set(fx_next["entry_fields"]["required"] + fx_next["entry_fields"]["optional"]) == set(RelativeOpen.__dataclass_fields__)
    assert fx_next["instruments"] == ["EURUSD"]
    assert catalog["engine"]["position_limit"] == 1
    assert catalog["costs"]["modes"] == ["data", "fixed"]
    assert catalog["costs"]["sizing_modes"] == ["fixed", "risk"]
    assert "M15" in catalog["timeframes"] and "EURUSD" in catalog["instruments"]


def test_simple_price_rule_is_equivalent_and_native_draft_is_unapproved():
    rule = {"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
            "entry": {"type": "market", "direction": "long"},
            "exit": {"stop": {"type": "price", "value": 1.0}, "target": {"type": "price", "value": 1.2}}}
    report = precheck_rule(rule)
    assert report["schema"] == "rule_precheck_v1"
    assert not report["rule_invalid"] and not report["engine_gaps"]
    assert report["field_mapping"]["market.symbol"] == "symbol"
    draft = render_rule_draft(rule, report)
    assert "| 狀態 | 草稿 |" in draft
    assert "## 止損" in draft and "## 止盈與出場" in draft


def test_invalid_vs_gap_and_limit_intrabar_nuance():
    report = precheck_rule({"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M1X"},
                            "entry": {"type": "limit", "direction": "long", "price": 1.1},
                            "exit": {"stop": {"type": "atr", "value": 2}}, "strategy": "close at London end"})
    assert any(i["field"] == "market.timeframe" and i["code"] == "RULE_INVALID" for i in report["rule_invalid"])
    assert any(i["field"] == "exit.stop" and i["code"] == "RULE_ENGINE_GAP" for i in report["engine_gaps"])
    assert capability_catalog()["engine"]["pending_same_bar"]["intrabar_fill"].endswith("target scan starts next M1")
    assert any(i["field"] == "strategy" and i["classification"] == "需裁定" for i in report["items"])


def test_required_stop_direction_and_price_sides_are_checked():
    report = precheck_rule({"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
                            "entry": {"type": "limit", "direction": "long", "price": 1.1},
                            "exit": {"stop": {"type": "price", "value": 1.2}, "target": {"type": "price", "value": 1.15}}})
    assert any("必須在入場價正確一側" in x["message"] for x in report["rule_invalid"])
    missing = precheck_rule({"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
                             "entry": {"type": "market", "direction": "long"}, "exit": {}})
    assert any(x["field"] == "exit.stop" for x in missing["rule_invalid"])


@pytest.mark.parametrize("direction,cases", [
    ("long", ((1.2, 1.2, True), (1.3, 1.2, True), (1.1, 1.2, False))),
    ("short", ((1.2, 1.2, True), (1.1, 1.2, True), (1.2, 1.1, False))),
])
def test_market_without_reference_price_checks_fixed_stop_target_order(direction, cases):
    base = {"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
            "entry": {"type": "market", "direction": direction},
            "exit": {"stop": {"type": "price", "value": 1.1},
                     "target": {"type": "price", "value": 1.2}}}
    # Equality and reversed ordering fail; correctly ordered prices remain valid.
    for stop, target, invalid in cases:
        base["exit"]["stop"]["value"], base["exit"]["target"]["value"] = stop, target
        report = precheck_rule(base)
        if invalid:
            assert any(item["field"] == "exit" and item["code"] == "RULE_INVALID"
                       for item in report["rule_invalid"])
        else:
            assert report["rule_invalid"] == []


def test_market_reference_price_preserves_entry_side_validation():
    rule = {"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
            "entry": {"type": "market", "direction": "long", "reference_price": 1.1},
            "exit": {"stop": {"type": "price", "value": 1.0},
                     "target": {"type": "price", "value": 1.2}}}
    report = precheck_rule(rule)
    assert report["rule_invalid"] == []


def test_external_markdown_is_escaped_and_signal_requires_review():
    rule = {"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
            "entry": {"type": "market", "direction": "long"},
            "exit": {"stop": {"type": "price", "value": 1.0}}, "signal": "x | y\n`raw`"}
    report = precheck_rule(rule)
    draft = render_rule_draft(rule, report)
    assert "x \\| y\\n\\`raw\\`" in draft
    assert any(x["field"] == "signal" and x["classification"] == "需裁定" for x in report["items"])


def test_malformed_nested_values_and_target_first_are_reported_without_crashing(tmp_path):
    rule = {"schema": "engine_rule_v1", "market": [], "entry": None, "exit": "invalid",
            "execution": {"same_bar": "target_first"}, "risk": {"sizing": {"mode": "fixed", "lots": .1, "martingale": True}}}
    report = precheck_rule(rule)
    assert any(i["field"] == "risk.sizing.martingale" and i["code"] == "RULE_ENGINE_GAP" for i in report["engine_gaps"])
    assert any(i["field"] == "execution.same_bar" and i["code"] == "RULE_ENGINE_GAP" for i in report["engine_gaps"])
    from fx.stratgen.sheet import parse
    draft_path = tmp_path / "規則單.md"
    draft_path.write_text(render_rule_draft(rule, report), encoding="utf-8")
    parsed = parse(draft_path)
    assert parsed.info_value("狀態") == "草稿"
    assert parsed.questions


def test_pending_order_requires_semantics_choice_and_maps_pending_prices():
    base = {"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
            "entry": {"type": "limit", "direction": "long", "price": 1.1},
            "exit": {"stop": {"type": "price", "value": 1.09}, "target": {"type": "price", "value": 1.12}}}
    report = precheck_rule(base)
    entry = next(i for i in report["items"] if i["field"] == "entry.type")
    assert entry["classification"] == "需裁定" and "中途成交" in entry["message"]
    assert report["field_mapping"]["exit.stop.value"] == "PlaceOrder.stop"
    assert report["field_mapping"]["exit.target.value"] == "PlaceOrder.target"
    base["entry"]["fill_semantics"] = "engine_native"
    opted = precheck_rule(base)
    assert next(i for i in opted["items"] if i["field"] == "entry.type")["classification"] == "等價"


def test_invalid_entry_price_cost_and_expiry_are_classified():
    base = {"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
            "entry": {"type": "market", "direction": "long", "price": 1.2},
            "exit": {"stop": {"type": "price", "value": 1.0}},
            "execution": {"cost_model": 42, "slippage_pips": -1}}
    report = precheck_rule(base)
    assert {x["field"] for x in report["rule_invalid"]} >= {"entry.price", "execution.cost_model", "execution.slippage_pips"}
    base["entry"] = {"type": "limit", "direction": "long", "price": 1.1, "expire_at": "yesterday"}
    report = precheck_rule(base)
    assert any(x["field"] == "entry.expire_at" and x["code"] == "RULE_INVALID" for x in report["rule_invalid"])
    base["entry"]["expire_at"] = "2026-11-26T10:00:00"
    report = precheck_rule(base)
    assert next(x for x in report["items"] if x["field"] == "entry.expire_at")["classification"] == "需裁定"


def test_unknown_cost_model_is_gap_and_definition_items_render_together():
    rule = {"schema": "engine_rule_v1", "market": {"symbol": "EURUSD", "timeframe": "M15"},
            "entry": {"type": "market", "direction": "long"},
            "exit": {"stop": {"type": "price", "value": 1.0}}, "signal": "cross",
            "indicators": ["ema"], "execution": {"cost_model": "custom_cost"}}
    report = precheck_rule(rule)
    assert any(x["field"] == "execution.cost_model" and x["code"] == "RULE_ENGINE_GAP" for x in report["engine_gaps"])
    draft = render_rule_draft(rule, report)
    assert "execution.cost_model" in draft and "indicators.0" in draft and "外部信號描述" not in draft


class _Plan:
    def __init__(self, plan): self.plan = plan
    def on_bar(self, ctx): return self.plan.get(ctx.now)


def _bars(over=None):
    over = over or {}
    rows = []
    for i, t in enumerate(pd.date_range("2024-07-10 10:00", periods=20, freq="1min", tz="UTC")):
        o, h, lo, c = over.get(i, (1.1000,) * 4)
        rows.append({"time": t, "bid_open": o, "bid_high": h, "bid_low": lo, "bid_close": c,
                     "ask_open": o + .0002, "ask_high": h + .0002, "ask_low": lo + .0002,
                     "ask_close": c + .0002, "volume": 1., "source": "synthetic"})
    return pd.DataFrame(rows)


def _backtest(data, plan):
    plan = {pd.Timestamp(k): v for k, v in plan.items()}
    return run_backtest(data, _Plan(plan), symbol="EURUSD", spec=SPEC, timeframe="M5",
                        segments=SYNTH_SEGMENTS, sizing=Sizing("fixed", lots=.1))


def test_engine_same_bar_stop_precedes_target_behavior():
    at = pd.Timestamp("2024-07-10 10:05", tz="UTC")
    data = _bars({7: (1.1000, 1.1015, 1.0985, 1.1000)})
    trade = _backtest(data, {at: Open("long", stop=1.0990, target=1.1010)}).trades[0]
    assert trade["exit_reason"] == "both_stop"


def test_engine_partial_close_records_piece_then_closes_remainder():
    at = pd.Timestamp("2024-07-10 10:05", tz="UTC")
    close_at = pd.Timestamp("2024-07-10 10:10", tz="UTC")
    trade = _backtest(_bars(), {at: Open("long", stop=1.0950), close_at: Close(fraction=.5)}).trades[0]
    assert len(trade["partial_exits"]) == 1
    assert trade["exit_reason"] == "end_of_data"


def test_limit_fill_same_bar_intrabar_vs_at_open_target_semantics():
    at = pd.Timestamp("2024-07-10 10:05", tz="UTC")
    order = PlaceOrder("limit", "long", 1.1000, stop=1.0980, target=1.1013)
    # Both bars reach the target. With a mid-bar fill the engine checks only the stop
    # in that M1; an open fill scans target immediately (same-M1 stop still wins).
    data = _bars({7: (1.1000, 1.1015, 1.0995, 1.1000)})
    intrabar = _backtest(data, {at: order}).trades[0]
    at_open = _backtest(_bars({7: (1.0997, 1.1015, 1.0995, 1.1000)}), {at: order}).trades[0]
    assert intrabar["exit_reason"] == "end_of_data"
    assert at_open["exit_reason"] == "target"
