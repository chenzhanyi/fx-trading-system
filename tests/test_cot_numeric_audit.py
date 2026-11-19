from scripts.audit_cot_numeric_sources import align_group, display_matches


def test_cot_display_rounding_supports_consistent_nearest_and_truncate_modes():
    assert display_matches(223430, 223000, 1000, "nearest")
    assert display_matches(223430, 223000, 1000, "truncate_toward_zero")
    assert not display_matches(239657, 228000, 1000, "nearest")


def test_cot_sequence_keeps_one_ordered_report_series_and_selected_dates():
    rows = [
        {"date": "2021-01-12", "long": 26131, "short": 11424, "net": 14707,
         "change_long": None, "change_short": None, "change_net": None,
         "_row_sha256": "a", "source_archive": "deacot2021.zip", "market_name": "NZD"},
        {"date": "2021-01-19", "long": 27997, "short": 12014, "net": 15983,
         "change_long": 1866, "change_short": 590, "change_net": 1276,
         "_row_sha256": "b", "source_archive": "deacot2021.zip", "market_name": "NZD"},
    ]
    tokens = [
        {"field": "net", "amount": 15000, "step": 1000,
         "whole_text": "net from 14.7k to 15.9k"},
        {"field": "net", "amount": 16000, "step": 1000,
         "whole_text": "net from 14.7k to 15.9k"},
    ]
    matches = align_group(rows, tokens)
    assert len(matches) == 1
    assert matches[0]["current_date"] == "2021-01-19"
    assert matches[0]["matched_dates"] == ["2021-01-12", "2021-01-19"]
