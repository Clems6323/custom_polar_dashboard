"""Normalize raw Polar skin temperature records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from ingestion.polar_accesslink.models import PolarSkinTemperature

# Polar sends exactly -1000.0 as the deviation when no baseline exists yet
_NO_BASELINE = -1000.0
# Range accepted by the domain models
_MIN_CELSIUS = 20.0
_MAX_CELSIUS = 42.0


@dataclass(frozen=True)
class SkinTemperatureNight:
    record_date: date
    temperature_celsius: float | None
    deviation_celsius: float | None


def normalize_skin_temperature(polar: PolarSkinTemperature) -> SkinTemperatureNight:
    """Translate a ``PolarSkinTemperature`` record.

    An implausible temperature (outside 20-42 °C) is dropped together with its
    deviation, which was derived from it.
    """
    temperature = polar.sleep_time_skin_temperature_celsius
    deviation = polar.deviation_from_baseline_celsius
    if deviation == _NO_BASELINE:
        deviation = None
    if temperature is not None and not _MIN_CELSIUS <= temperature <= _MAX_CELSIUS:
        temperature = deviation = None
    return SkinTemperatureNight(date.fromisoformat(polar.sleep_date), temperature, deviation)
