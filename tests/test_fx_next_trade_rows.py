import csv
import io
import json

from fx.external.intake import ExternalIntake

FIELDS = ("strategy_id", "symbol", "direction", "entry_time_utc", "exit_time_utc", "r", "exit_reason", "r_double", "mfe_r", "mae_r", "strategy_type", "timeframe", "variant", "source")
PERIODS = {"tune": ("2015-01-01", "2021-01-01"), "validate": ("2021-01-01", "2024-01-01"), "holdout": ("2024-01-01", None)}

def row(entry="2020-01-01T00:00:00Z", exit="2020-01-02T00:00:00Z"):
    return dict(strategy_id="s", symbol="EURUSD", direction="long", entry_time_utc=entry, exit_time_utc=exit, r="1", exit_reason="", r_double="", mfe_r="", mae_r="", strategy_type="", timeframe="H1", variant="", source="fixture")

def test_offsets_normalized_and_source_fields_retained():
    r = row("2020-01-01T08:00:00+08:00", "2020-01-02T00:00:00Z")
    result, errors = ExternalIntake._research("t.csv", csv_file([r]), fx_next=True, periods=PERIODS)
    trade = result["trades"][0]
    assert not errors
    assert trade["entry_time_utc"] == "2020-01-01T00:00:00Z"
    assert trade["entry_time_original"] == "2020-01-01T08:00:00+08:00"
    assert trade["source"] == "fixture" and trade["source_line"] == 2
    assert trade["usage"] == {"entry_segment": "tune", "exit_segment": "tune", "purpose": "tune_reference", "source_period_ok": True}

def csv_file(rows):
    f = io.StringIO(); w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n"); w.writeheader(); w.writerows(rows); return f.getvalue()

def test_boundaries_and_prior_date_are_local_outside_but_source_period_ok():
    r = row("2014-12-31T23:59:59Z", "2015-01-01T00:00:00Z")
    result, _ = ExternalIntake._research("t.csv", csv_file([r]), fx_next=True, periods=PERIODS)
    assert result["trades"][0]["usage"]["source_period_ok"] is True
    assert result["trades"][0]["usage"]["purpose"] == "reference_only"
    assert result["trades"][0]["usage"]["entry_segment"] == "outside"

def test_mixed_cutoff_disqualifies_early_rows():
    result, _ = ExternalIntake._research("t.json", json.dumps({"format":"fx-research-trades", "version":1, "trades":[row(), row("2021-12-31T00:00:00Z", "2022-01-01T00:00:00Z")]}), fx_next=True, periods=PERIODS)
    assert result["trades"][0]["usage"]["source_period_ok"] is False
    assert result["trades"][0]["usage"]["source_period_reason"] == "file_contains_source_cutoff_violation"

def test_malformed_row_and_ignored_flags():
    source = row(); source["approved"] = "yes"
    payload = {"format":"fx-research-trades", "version":1, "trades":[source, {"strategy_id":"bad"}]}
    flags = []
    result, errors = ExternalIntake._research("t.json", json.dumps(payload), fx_next=True, periods=PERIODS, ignored_flags=flags)
    assert errors and result["trades"][0]["usage"]["source_period_ok"] is False
    assert any(f["field"].endswith("approved") for f in flags)

def test_bad_canonical_json_and_csv_rejected():
    _, errors = ExternalIntake._research("t.json", '{"trades":[]}', fx_next=True, periods=PERIODS)
    assert errors[0]["code"] == "invalid_file"

def test_csv_subset_reordered_fields_and_extension_preserved():
    columns = ["source", "direction", "entry_time_utc", "strategy_id", "symbol", "exit_time_utc", "r", "legs"]
    f = io.StringIO()
    w = csv.DictWriter(f, fieldnames=columns, lineterminator="\n")
    w.writeheader()
    w.writerow({"source":"vendor", "direction":"short", "entry_time_utc":"2020-01-01T00:00:00Z", "strategy_id":"s", "symbol":"EURUSD", "exit_time_utc":"2020-01-02T00:00:00Z", "r":"1", "legs":"2"})
    result, errors = ExternalIntake._research("t.csv", f.getvalue(), fx_next=True, periods=PERIODS)
    assert not errors
    assert result["trades"][0]["source_fields"] == {"legs":"2"}

def test_ragged_csv_physical_line_and_empty_source_fail_closed():
    bad = ",".join(FIELDS) + "\n" + ",".join(["s", "EURUSD", "long", "2020-01-01T00:00:00Z", "2020-01-02T00:00:00Z", "1"]) + "\n"
    result, errors = ExternalIntake._research("t.csv", bad, fx_next=True, periods=PERIODS)
    assert errors[0]["code"] == "invalid_row_width"
    assert errors[0]["line"] == 2
    empty, errors = ExternalIntake._research("t.json", json.dumps({"format":"fx-research-trades", "version":1, "trades":[]}), fx_next=True, periods=PERIODS)
    assert errors[0]["code"] == "empty_source" and empty["source_period_ok"] is False

def test_optional_nested_numeric_and_bad_enum_rejected():
    for change in ({"r_double": {"nested": True}}, {"variant": "forged"}, {"strategy_type": False}):
        source = row(); source.update(change)
        _, errors = ExternalIntake._research("t.json", json.dumps({"format":"fx-research-trades", "version":1, "trades":[source]}), fx_next=True, periods=PERIODS)
        assert errors

def test_null_identity_is_rejected_and_approval_extensions_are_sanitized():
    invalid = row(); invalid["strategy_id"] = None
    result, errors = ExternalIntake._research("t.json", json.dumps({"format":"fx-research-trades", "version":1, "trades":[invalid]}), fx_next=True, periods=PERIODS)
    assert errors and result["source_period_ok"] is False
    source = row(); source["legs"] = [{"count": 2, "approved": True}]
    flags = []
    result, errors = ExternalIntake._research("t.json", json.dumps({"format":"fx-research-trades", "version":1, "vendor":"x", "trades":[source]}), fx_next=True, periods=PERIODS, ignored_flags=flags)
    assert not errors and result["trades"][0]["source_fields"] == {"legs":[{"count":2}]}
    assert result["source_metadata"] == {"format":"fx-research-trades", "version":1, "vendor":"x"}

def test_unsafe_wrapper_metadata_rejected():
    _, errors = ExternalIntake._research("t.json", '{"format":"fx-research-trades","version":1,"note":NaN,"trades":[]}', fx_next=True, periods=PERIODS)
    assert errors and errors[0]["code"] == "invalid_file"
    _, errors = ExternalIntake._research("t.csv", "strategy_id,symbol\ns,EURUSD\n", fx_next=True, periods=PERIODS)
    assert errors[0]["code"] == "invalid_file"
