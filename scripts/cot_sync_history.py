#!/usr/bin/env python3
"""Mirror official CFTC annual COT ZIPs without treating retrieval headers as release evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

BASE = "https://www.cftc.gov/files/dea/history/"
ARCHIVES = {
    "legacy_futures_only": "deacot{year}.zip",
    "legacy_combined": "deahistfo{year}.zip",
    "disaggregated_futures_only": "fut_disagg_txt_{year}.zip",
    "disaggregated_combined": "com_disagg_txt_{year}.zip",
    "tff_futures_only": "fut_fin_txt_{year}.zip",
    "tff_combined": "com_fin_txt_{year}.zip",
}


def fetch(url: str, timeout: int = 60) -> bytes:
    req = Request(url, headers={"User-Agent": "COT research archive mirror/1.0"})
    with urlopen(req, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError(f"CFTC returned HTTP {response.status}: {url}")
        data = response.read()
        if response.headers.get_content_type() != "application/zip" or not data.startswith(b"PK"):
            raise RuntimeError(f"unexpected response for official ZIP: {url}")
        return data


def sync(root: Path, years: range, *, pause_s: float = 0.15) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    entries = []
    for year in years:
        for series, pattern in ARCHIVES.items():
            name = pattern.format(year=year)
            url = BASE + name
            data = fetch(url)
            digest = hashlib.sha256(data).hexdigest()
            target = root / name
            if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise RuntimeError(f"existing official archive SHA changed: {target}")
            if not target.exists():
                fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", dir=root)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(tmp_name, target)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
            entries.append({"series": series, "year": year, "url": url, "path": name,
                            "size_bytes": len(data), "sha256": digest,
                            "retrieved_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            time.sleep(pause_s)
    manifest = {"schema": "cftc-cot-archive-mirror-v1", "source": "CFTC Historical Compressed",
                "source_index": "https://www.cftc.gov/MarketReports/CommitmentsofTraders/HistoricalCompressed/index.htm",
                "archives": entries}
    out = root / "archive-manifest.json"
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, out)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(".cache/cot-intake/official-originals"))
    parser.add_argument("--start-year", type=int, default=2014)
    parser.add_argument("--end-year", type=int, default=2023)
    parser.add_argument("--pause", type=float, default=0.15)
    args = parser.parse_args()
    if not (2000 <= args.start_year <= args.end_year <= datetime.now(timezone.utc).year):
        parser.error("year range is invalid")
    manifest = sync(args.root, range(args.start_year, args.end_year + 1), pause_s=args.pause)
    print(f"saved {len(manifest['archives'])} CFTC official ZIPs to {args.root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
