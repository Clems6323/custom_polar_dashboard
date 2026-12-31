"""Split date ranges to fit AccessLink's maximum query span."""

from __future__ import annotations

from datetime import date, timedelta

# cardio-load and skin-temperature reject ranges longer than this (inclusive days)
MAX_RANGE_DAYS = 28


def date_windows(
    start: date, end: date, max_days: int = MAX_RANGE_DAYS
) -> list[tuple[date, date]]:
    """Split [start, end] into consecutive inclusive windows, oldest first."""
    windows: list[tuple[date, date]] = []
    while start <= end:
        window_end = min(start + timedelta(days=max_days - 1), end)
        windows.append((start, window_end))
        start = window_end + timedelta(days=1)
    return windows
