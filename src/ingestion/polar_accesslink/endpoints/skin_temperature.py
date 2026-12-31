"""Polar AccessLink skin temperature endpoint.

URL pattern (user identified by Bearer token):
  GET /v3/users/biosensing/skintemperature?from=&to=  → list of nightly records

The range is at most 28 days; an empty 204 response means no data.
"""

from __future__ import annotations

import logging
from datetime import date

import httpx

from ingestion.polar_accesslink.client import PolarClient
from ingestion.polar_accesslink.models import PolarSkinTemperature

logger = logging.getLogger(__name__)


def _is_404(exc: BaseException) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404


class SkinTemperatureEndpoint:
    """Wraps the ``/users/biosensing/skintemperature`` AccessLink v3 endpoint."""

    def __init__(self, client: PolarClient) -> None:
        self._client = client

    def list_range(self, start: date, end: date) -> list[PolarSkinTemperature]:
        """Return nightly records for [start, end] (at most 28 days inclusive)."""
        try:
            data = self._client.get(
                "/users/biosensing/skintemperature",
                params={"from": start.isoformat(), "to": end.isoformat()},
            )
        except Exception as exc:
            if _is_404(exc):
                return []
            raise
        if data is None:
            return []
        records = [PolarSkinTemperature(**item) for item in data]
        logger.info("Skin temperature data available for %d nights", len(records))
        return records
