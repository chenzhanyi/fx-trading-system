from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "src")]

from cot_capture_weekly_range import official_index_map, weekly_report_links


def test_official_2013_december_31_relative_index_link_and_weekly_page():
    # Captured structure from the official CFTC 2013-12-31 index page. That old
    # parent table uses `cot123113.html` without a slash; the weekly page's H1
    # spells out the date and its report links point into the 2014 archive.
    parent = (b'<td><a href="cot123113.html" data-cke-saved-href="cot123113.html" '
              b'target="_top">31</a></td>')
    parent_links = official_index_map(parent,
        "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalViewable/index.htm")
    weekly_url = parent_links["2013-12-31"]
    assert weekly_url.endswith("/HistoricalViewable/cot123113.html")

    weekly = ("<h1>Historical Viewable</h1>"
        "<h1>Commitments of Traders Reports – December 31, 2013</h1>"
        '<a href="/files/dea/cotarchives/2014/futures/deacmelf123113.htm">CME</a>'
        '<a href="/files/dea/cotarchives/2014/futures/deacmxlf123113.htm">COMEX</a>'
        '<a href="/files/dea/cotarchives/2014/options/deacmelof123113.htm">CME combined</a>'
        '<a href="/files/dea/cotarchives/2014/options/deacmxlof123113.htm">COMEX combined</a>'
        '<a href="/files/dea/cotarchives/2014/futures/financial_lf123113.htm">TFF</a>'
        '<a href="/files/dea/cotarchives/2014/options/financial_lof123113.htm">TFF combined</a>'
        '<a href="/files/dea/cotarchives/2014/futures/other_lf123113.htm">Other</a>'
        '<a href="/files/dea/cotarchives/2014/options/other_lof123113.htm">Other combined</a>').encode()
    links = weekly_report_links(weekly, weekly_url, "2013-12-31")
    assert len(links) == 8
    assert links[("legacy", "futures_only", "deacmelf")].endswith("/futures/deacmelf123113.htm")
    assert links[("legacy", "combined", "deacmelof")].endswith("/options/deacmelof123113.htm")
    assert links[("tff", "futures_only", "financial_lf")].endswith("/futures/financial_lf123113.htm")
    assert links[("disaggregated", "combined", "other_lof")].endswith("/options/other_lof123113.htm")

