"""Cost helpers for the optional fx-next compatibility fill mode.

EURUSD annual swap rates are copied from the upstream T124 instruments file
(values_as_of 2026-10-23, swap_by_year; marked research assumptions there).
Rates are USD per 1,000 EUR, charged at New York 17:00; Wednesday is triple.
"""
from __future__ import annotations

import pandas as pd

EURUSD_SWAP_BY_YEAR = {
    2015: (-0.021226, -0.010492), 2016: (-0.034504, 0.002882),
    2017: (-0.054425, 0.022139), 2018: (-0.083734, 0.049993),
    2019: (-0.090418, 0.058432), 2020: (-0.038403, 0.005788),
    2021: (-0.030399, -0.003402), 2022: (-0.056521, 0.026417),
    2023: (-0.061274, 0.030374), 2024: (-0.052385, 0.021485),
    2025: (-0.068386, 0.037486), 2026: (-0.0592, 0.0283),
}


def eurusd_swap_usd(direction: int, lots: float, contract_size: float,
                    entry_time, exit_time) -> tuple[float, int]:
    """Return annual-table swap USD and counted rollovers for an EURUSD trade."""
    entry = pd.Timestamp(entry_time)
    exit_ = pd.Timestamp(exit_time)
    entry = entry.tz_localize("UTC") if entry.tzinfo is None else entry.tz_convert("UTC")
    exit_ = exit_.tz_localize("UTC") if exit_.tzinfo is None else exit_.tz_convert("UTC")
    if exit_ <= entry:
        return 0.0, 0
    local_start = entry.tz_convert("America/New_York").date()
    local_end = exit_.tz_convert("America/New_York").date()
    days = pd.date_range(local_start, local_end, freq="D")
    total, nights = 0.0, 0
    rate_index = 0 if direction > 0 else 1
    for day in days:
        if day.weekday() >= 5:
            continue
        roll = pd.Timestamp(day.date()).tz_localize("America/New_York") + pd.Timedelta(hours=17)
        roll = roll.tz_convert("UTC")
        if not (entry < roll <= exit_):
            continue
        rates = EURUSD_SWAP_BY_YEAR.get(day.year)
        if rates is None:
            raise ValueError(f"fx-next EURUSD swap rate unavailable for {day.year}")
        multiplier = 3 if day.weekday() == 2 else 1
        total += rates[rate_index] * lots * contract_size / 1000.0 * multiplier
        nights += multiplier
    return total, nights
