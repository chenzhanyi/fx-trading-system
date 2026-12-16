"""歷史品質檢查和即時營運的日曆相互獨立。"""
import json

import pandas as pd
import pytest

from conftest import make_m1
from fx.data import config, history_calendar, quality, store
from fx.web.console import QualityJob
from fx.web.data_health import archive_coverage, freshness


def check(symbol, source, first, last):
    stamps = pd.to_datetime([first, last], utc=True)
    sources = pd.Series([source, source] if isinstance(source, str) else source)
    issues, audit = [], []
    session = config.symbol("XAUUSD" if symbol == "XAUUSD" else "EURUSD")["session"]
    result = quality.count_gaps(pd.Series(stamps), session, 30, issues=issues, audit=audit,
                                calendar=history_calendar.load(), symbol=symbol, sources=sources)
    return result, issues, audit


def test_early_close_is_by_symbol_provider_dst_and_half_open_boundary():
    c = history_calendar.load()
    t = pd.to_datetime(["2024-05-27 18:29", "2024-05-27 18:30", "2024-05-27 22:00"], utc=True)
    assert c.mask(t, "XAUUSD", "OANDA").tolist() == [0, 1, 0]
    assert c.mask(t, "EURUSD", "OANDA").tolist() == [0, 0, 0]
    assert c.mask(t, "XAUUSD", "FXCM").tolist() == [0, 0, 0]
    for source, expected in (("oanda", "closed"), ("archive", "gap"), ("other", "review")):
        _, issues, audit = check("XAUUSD", source, "2024-05-27 18:29", "2024-05-27 22:00")
        assert audit[0]["status"] == expected and bool(issues) == (expected == "gap")
    assert quality.open_mask(t, config.symbol("XAUUSD")["session"]).all()


def test_threshold_applies_after_subtracting_only_the_confirmed_part():
    for minute, expected in ((28, 1), (29, 0)):
        (n, longest), issues, audit = check("XAUUSD", "archive", f"2020-11-26 17:{minute}", "2020-11-26 23:00")
        assert n == expected and longest == 30 + expected
        assert audit[0]["evidence"] == ["fx2011"] and audit[0]["events"] == ["感恩節"]
        if expected:
            assert pd.Timestamp(issues[0]["end"]) == pd.Timestamp("2020-11-26T17:59Z")
        else:
            assert not issues


def test_fxcm_christmas_is_not_a_blanket_closure():
    _, issues, audit = check("EURUSD", "archive", "2023-12-24 21:59", "2023-12-24 23:00")
    assert len(issues) == 1 and audit[0]["status"] == "gap"
    _, issues, audit = check("USDJPY", "archive", "2023-12-24 21:59", "2023-12-24 23:00")
    assert not issues and audit[0]["status"] == "review"
    _, issues, audit = check("EURGBP", "archive", "2021-12-24 18:59", "2021-12-26 22:00")
    assert not issues and audit[0]["status"] == "closed"
    _, issues, audit = check("XAUUSD", "archive", "2015-06-30 20:59", "2015-07-01 00:45")
    assert not issues and audit[0]["status"] == "review"


def test_known_source_cutover_and_unrelated_source_switch():
    _, issues, audit = check("EURUSD", ["archive", "oanda"], "2023-12-29 21:59", "2024-01-01 22:00")
    assert len(issues) == 1 and len(audit) == 1
    assert pd.Timestamp(issues[0]["start"]) == pd.Timestamp("2023-12-31T22:00Z")
    assert pd.Timestamp(issues[0]["end"]) == pd.Timestamp("2023-12-31T23:59Z")
    assert audit[0]["source"] == "mixed"
    _, issues, audit = check("EURUSD", ["archive", "oanda"], "2021-12-24 18:59", "2021-12-24 20:00")
    assert not issues and audit[0]["status"] == "review"


def test_report_and_console_agree_across_files_without_returning_prices(tmp_path, monkeypatch):
    frame = make_m1(pd.to_datetime(["2024-12-31 21:58", "2025-01-01 22:05"], utc=True))
    frame["source"] = "oanda"
    store.merge_write(tmp_path, "EURUSD", frame)
    spec = {"EURUSD": config.symbol("EURUSD")}
    job = QualityJob(tmp_path, spec, {}, 30, tmp_path / "cache.json")
    a = job.compute()
    b = quality.build(tmp_path, spec, 30)
    for rep in (a, b):
        row = rep["symbols"]["EURUSD"]
        assert row["summary"] == {"before": 1, "closed": 1, "review": 0, "gaps": 0}
        assert not row["issues"] and "bid_open" not in json.dumps(row)
    path = tmp_path / "calendar.csv"
    path.write_bytes(history_calendar.PATH.read_bytes() + b"\n")
    monkeypatch.setattr(history_calendar, "PATH", path)
    assert a["fingerprint"] != job.fingerprint()


def test_calendar_validation_and_current_holiday_health():
    record = "FXCM,USDJPY,2020-01-01 09:00,2020-01-01 12:00,closed,NY,a\n"
    header = "source,symbol,start_ny,end_ny,state,event,evidence\n"
    for bad in ("", record + record, record.replace("NY,a", "NY,"), record.replace("12:00", "09:00")):
        with pytest.raises(ValueError):
            history_calendar.Calendar((header + bad).encode())
    during = pd.Timestamp("2024-12-25T15:00Z")
    bars = {"M1": {"last": "2024-12-24T21:58Z", "last_source": "oanda"}}
    args = {"session": config.symbol("EURUSD")["session"], "symbol": "EURUSD", "calendar": history_calendar.load()}
    assert freshness(bars, now=during, **args)["state"] == "latest"
    assert freshness(bars, now=pd.Timestamp("2024-12-25T22:06Z"), **args)["lag_minutes"] == 1


def test_offline_only_checks_expected_years():
    years = list(range(2015, 2024))
    assert archive_coverage({"M1": {"years": years}})["state"] == "archived"
    years.remove(2020)
    assert archive_coverage({"M1": {"years": years}})["missing_years"] == [2020]
    assert archive_coverage({"M1": {"bad_files": 1}})["state"] == "unreadable"


def test_long_lag_and_weekend_do_not_count_closed_minutes():
    t = pd.Timestamp("2024-12-13T21:59Z")
    now = pd.Timestamp("2024-12-29T22:03Z")
    session = config.symbol("EURUSD")["session"]
    c = history_calendar.load()
    result = freshness({"M1": {"last": t.isoformat(), "last_source": "oanda"}}, session, now,
                       symbol="EURUSD", calendar=c)
    assert result["lag_minutes"] == 10 * 1440 - (1440 + 6) + 3
