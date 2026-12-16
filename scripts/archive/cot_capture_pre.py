#!/usr/bin/env python3
"""Capture raw CFTC Public Reporting Environment rows for the approved contracts."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DATASETS = {
    "legacy": ("srt6-5q2f", (
        "noncomm_positions_long_all", "noncomm_positions_short_all", "noncomm_postions_spread_all",
        "comm_positions_long_all", "comm_positions_short_all", "nonrept_positions_long_all",
        "nonrept_positions_short_all", "change_in_noncomm_long_all", "change_in_noncomm_short_all",
        "change_in_noncomm_spead_all", "change_in_comm_long_all", "change_in_comm_short_all",
        "change_in_nonrept_long_all", "change_in_nonrept_short_all", "pct_of_oi_noncomm_long_all",
        "pct_of_oi_noncomm_short_all")),
    "disaggregated": ("rxbv-e226", (
        "prod_merc_positions_long", "prod_merc_positions_short", "swap_positions_long_all",
        "swap__positions_short_all", "swap__positions_spread_all", "m_money_positions_long_all",
        "m_money_positions_short_all", "m_money_positions_spread", "other_rept_positions_long",
        "other_rept_positions_short", "other_rept_positions_spread", "nonrept_positions_long_all",
        "nonrept_positions_short_all", "change_in_prod_merc_long", "change_in_prod_merc_short",
        "change_in_swap_long_all", "change_in_swap_short_all", "change_in_swap_spread_all",
        "change_in_m_money_long_all", "change_in_m_money_short_all", "change_in_m_money_spread",
        "change_in_other_rept_long", "change_in_other_rept_short", "change_in_other_rept_spread")),
    "tff": ("udgc-27he", (
        "dealer_positions_long_all", "dealer_positions_short_all", "dealer_positions_spread_all",
        "asset_mgr_positions_long", "asset_mgr_positions_short", "asset_mgr_positions_spread",
        "lev_money_positions_long", "lev_money_positions_short", "lev_money_positions_spread",
        "other_rept_positions_long", "other_rept_positions_short", "other_rept_positions_spread",
        "nonrept_positions_long_all", "nonrept_positions_short_all", "change_in_dealer_long_all",
        "change_in_dealer_short_all", "change_in_dealer_spread_all", "change_in_asset_mgr_long",
        "change_in_asset_mgr_short", "change_in_asset_mgr_spread", "change_in_lev_money_long",
        "change_in_lev_money_short", "change_in_lev_money_spread", "change_in_other_rept_long",
        "change_in_other_rept_short", "change_in_other_rept_spread")),
}
COMMON_FIELDS = ("id", "report_date_as_yyyy_mm_dd", "cftc_contract_market_code", "cftc_market_code",
                 "market_and_exchange_names", "contract_market_name", "open_interest_all",
                 "change_in_open_interest_all", "contract_units", "futonly_or_combined")
DEFAULT_CODES = ("088691", "090741", "092741", "096742", "097741", "099741", "112741", "232741")
BASE = "https://publicreporting.cftc.gov/resource/"


def query_url(dataset_id: str, fields: tuple[str, ...], codes: tuple[str, ...], start_year: int,
              end_year: int, offset: int, limit: int) -> str:
    code_list = ",".join(f"'{code}'" for code in sorted(codes))
    where = (f"cftc_contract_market_code in ({code_list}) "
             f"AND report_date_as_yyyy_mm_dd >= '{start_year}-01-01T00:00:00.000' "
             f"AND report_date_as_yyyy_mm_dd < '{end_year + 1}-01-01T00:00:00.000'")
    select = ",".join((*COMMON_FIELDS, *fields, ":created_at", ":updated_at"))
    params = {"$select": select, "$where": where,
              "$order": "report_date_as_yyyy_mm_dd ASC,id ASC", "$limit": str(limit), "$offset": str(offset)}
    return BASE + dataset_id + ".json?" + urlencode(params)


def fetch_page(url: str, timeout_s: int = 90) -> bytes:
    request = Request(url, headers={"User-Agent": "COT research evidence mirror/1.0"})
    with urlopen(request, timeout=timeout_s) as response:
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise RuntimeError(f"unexpected CFTC PRE response: HTTP {response.status}")
        raw = response.read()
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise RuntimeError("CFTC PRE response is not a JSON row array")
    return raw


def atomic_write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def capture(root: Path, codes: tuple[str, ...] = DEFAULT_CODES, start_year: int = 2014,
            end_year: int = 2023, *, limit: int = 50000, pause_s: float = 0.2) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    pages = []
    for report_type, (dataset_id, fields) in DATASETS.items():
        offset = 0
        while True:
            url = query_url(dataset_id, fields, codes, start_year, end_year, offset, limit)
            raw = fetch_page(url)
            rows = json.loads(raw)
            if any(str(row.get("cftc_contract_market_code")) not in codes for row in rows):
                raise RuntimeError(f"CFTC returned unrequested contract code for {report_type}")
            if any(not row.get(":created_at") or not row.get(":updated_at") for row in rows):
                raise RuntimeError(f"PRE created/updated timestamps missing in {report_type}")
            page_name = f"pre-{report_type}-{offset:06d}.json"
            atomic_write(root / page_name, raw)
            pages.append({"report_type": report_type, "dataset_id": dataset_id, "url": url,
                          "file": page_name, "offset": offset, "row_count": len(rows),
                          "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                          "captured_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            if len(rows) < limit:
                break
            offset += limit
            time.sleep(pause_s)
    manifest = {"schema": "cftc-pre-capture-v1", "source": "CFTC Public Reporting Environment",
                "dataset_ids": {name: value[0] for name, value in DATASETS.items()},
                "start_year": start_year, "end_year": end_year,
                "contract_codes": sorted(codes), "selection": "full source rows incl. :created_at and :updated_at",
                "release_time_policy": "PRE system timestamps are preserved verbatim; date fields and download times are not release evidence",
                "pages": pages}
    atomic_write(root / "pre-manifest.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(".cache/cot-intake/pre-2014-23"))
    parser.add_argument("--start-year", type=int, default=2014)
    parser.add_argument("--end-year", type=int, default=2023)
    parser.add_argument("--limit", type=int, default=50000)
    args = parser.parse_args()
    manifest = capture(args.root, start_year=args.start_year, end_year=args.end_year, limit=args.limit)
    print(f"captured {len(manifest['pages'])} official PRE page(s), rows by dataset: ")
    for report_type in DATASETS:
        print(report_type, sum(p["row_count"] for p in manifest["pages"] if p["report_type"] == report_type))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
