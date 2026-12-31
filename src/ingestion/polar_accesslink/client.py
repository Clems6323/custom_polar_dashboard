"""Polar AccessLink HTTP client.

Wraps httpx with:
- Bearer token injection from ``TokenStore``
- Automatic token refresh on 401 (if a refresh token is available)
- Exponential back-off retry on 5xx errors (via tenacity)
- ``PolarRateLimitError`` on 429 (never retried here)
- Structured logging of every request/response
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import Any

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from ingestion.polar_accesslink.auth import PolarOAuth2, TokenData, TokenStore

logger = logging.getLogger(__name__)

_API_BASE = "https://www.polaraccesslink.com/v3"
_MAX_RETRIES = 3


class PolarRateLimitError(Exception):
    """The AccessLink rate limit is exhausted (HTTP 429)."""

    def __init__(self, retry_after_seconds: int | None = None) -> None:
        self.retry_after_seconds = retry_after_seconds
        wait = (
            f"run again in {max(1, math.ceil(retry_after_seconds / 60))} min"
            if retry_after_seconds is not None
            else "run again later"
        )
        super().__init__(f"rate limit reached, {wait}")


def _header_ints(headers: httpx.Headers, name: str) -> list[int]:
    """Parse a header such as ``'520, 5100'``; empty list when missing or malformed."""
    try:
        return [int(part) for part in headers.get(name, "").split(",")]
    except ValueError:
        return []


def _retry_after_seconds(headers: httpx.Headers) -> int | None:
    """Seconds until the exhausted limit resets.

    Each ``RateLimit-*`` header carries the 15-minute value, then the 24-hour one.
    """
    reset = _header_ints(headers, "ratelimit-reset")
    if not reset:
        return None
    usage = _header_ints(headers, "ratelimit-usage")
    limit = _header_ints(headers, "ratelimit-limit")
    exhausted = [r for r, u, lim in zip(reset, usage, limit, strict=False) if u >= lim]
    return max(exhausted) if exhausted else reset[0]


def _is_server_error(exc: BaseException) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500


def _retry_on_server_error(f: Callable[..., Any]) -> Callable[..., Any]:
    return retry(
        retry=retry_if_exception(_is_server_error),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        stop=stop_after_attempt(_MAX_RETRIES),
        reraise=True,
    )(f)


class PolarClient:
    """Authenticated HTTP client for the Polar AccessLink v3 API.

    Token refresh is attempted transparently on a single 401 response.
    After a successful refresh the ``TokenStore`` is updated so the new
    token survives process restarts.
    """

    def __init__(
        self,
        token_store: TokenStore,
        oauth: PolarOAuth2,
    ) -> None:
        self._token_store = token_store
        self._oauth = oauth
        self._token: TokenData | None = token_store.load()

    # ------------------------------------------------------------------
    # Public request helpers
    # ------------------------------------------------------------------

    def get(self, path: str, *, params: dict[str, str] | None = None) -> Any:
        return self._request("GET", path, params=params)

    def get_url(self, url: str) -> Any:
        """Perform a GET request against an absolute URL (e.g. exercise links)."""
        return self._request_url("GET", url)

    def post(self, path: str, *, json: Any = None) -> httpx.Response:
        return self._raw_request("POST", path, json=json)

    def put(self, path: str) -> httpx.Response:
        return self._raw_request("PUT", path)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            raise RuntimeError("No token available — run polar_auth.py first")
        return {
            "Authorization": f"Bearer {self._token.access_token}",
            "Accept": "application/json",
        }

    @_retry_on_server_error
    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{_API_BASE}{path}"
        return self._request_url(method, url, **kwargs)

    @_retry_on_server_error
    def _request_url(self, method: str, url: str, **kwargs: Any) -> Any:
        with httpx.Client(timeout=60) as client:
            resp = client.request(method, url, headers=self._headers(), **kwargs)
            if resp.status_code == 401:
                logger.warning("401 — attempting token refresh")
                self._refresh_token()
                resp = client.request(method, url, headers=self._headers(), **kwargs)
            if resp.status_code == 429:
                raise PolarRateLimitError(_retry_after_seconds(resp.headers))
            resp.raise_for_status()
            logger.debug("%s %s → %d", method, url, resp.status_code)
            if resp.text:
                return resp.json()
            return None

    @_retry_on_server_error
    def _raw_request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{_API_BASE}{path}"
        with httpx.Client(timeout=60) as client:
            resp = client.request(method, url, headers=self._headers(), **kwargs)
            if resp.status_code == 401:
                logger.warning("401 — attempting token refresh")
                self._refresh_token()
                resp = client.request(method, url, headers=self._headers(), **kwargs)
            logger.debug("%s %s → %d", method, url, resp.status_code)
            return resp

    def _refresh_token(self) -> None:
        if self._token is None or not self._token.refresh_token:
            raise RuntimeError(
                "Token expired and no refresh token is available. "
                "Re-run the OAuth flow with polar_auth.py."
            )
        logger.info("Refreshing Polar access token")
        new_token = self._oauth.refresh(
            self._token.refresh_token,
            self._token.polar_user_id,
        )
        self._token = new_token
        self._token_store.save(new_token)
