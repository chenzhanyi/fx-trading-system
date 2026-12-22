"""Verify and link one immutable cached workstation market object."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path


def link_verified(cache: Path, target: Path, digest: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("cached market file checksum is invalid")
    source = cache / f"{digest}.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    checksum = hashlib.sha256()
    try:
        os.link(source, target)
    except OSError:
        # Some Windows filesystems disallow hardlinks. Verify while copying.
        with source.open("rb") as stream, target.open("xb") as out:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
                out.write(block)
    else:
        with target.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
    if checksum.hexdigest() != digest:
        target.unlink()
        raise ValueError("cached market file checksum mismatch")


def timestamps_within(source, start, end):
    """Prove the full file fits from Parquet statistics, or require a filtered read."""
    from datetime import timedelta
    import pyarrow.parquet as pq

    metadata = pq.read_metadata(source)
    index = metadata.schema.names.index("time")
    last = end - timedelta(minutes=1)
    for group in range(metadata.num_row_groups):
        column = metadata.row_group(group).column(index)
        stats = column.statistics
        if column.num_values and (stats is None or not stats.has_min_max or stats.null_count != 0
                                  or not start <= stats.min <= stats.max <= last):
            return False
    return True


def clip_m1(source, target, start, end, *, check=None):
    from datetime import timedelta
    import pyarrow.dataset as ds
    from pyarrow.parquet import ParquetWriter

    data = ds.dataset(source, format="parquet")
    bounds = ((ds.field("time") >= start.to_pydatetime())
              & (ds.field("time") <= (end - timedelta(minutes=1)).to_pydatetime()))
    with ParquetWriter(target, data.schema) as writer:
        for batch in data.to_batches(filter=bounds, batch_size=65536):
            if check is not None:
                check()
            writer.write_batch(batch)


def materialize_year(cache, target, digest, year, warm, end):
    """Give the job only complete M1 bars inside its actual warmup and execution window."""
    import pandas as pd

    first = pd.Timestamp(year=year, month=1, day=1, tz="UTC")
    lower, upper = max(first, warm), min(first + pd.offsets.YearBegin(), end)
    if lower >= upper:
        raise ValueError("工作站行情年度超出本次暖機或回測區間")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
        verified = Path(scratch) / "verified.parquet"
        link_verified(cache, verified, digest)
        if timestamps_within(verified, lower, upper):
            verified.replace(target)
        else:
            clipped = Path(scratch) / "window.parquet"
            clip_m1(verified, clipped, lower, upper)
            clipped.replace(target)
