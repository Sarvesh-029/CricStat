"""OpenCricket API v1 client.

Authentication: Authorization: Bearer <OPENCRICKET_API_KEY>
Response envelope: {"data": ..., "meta": {...}} or {"error": {...}, "meta": {...}}.
Official contract: https://opencricketapi.com/openapi.json
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests
from requests import Response

from ..config import settings

logger = logging.getLogger(__name__)
_RETRYABLE = {500, 502, 503, 504}


class OpenCricketError(Exception):
    """Raised for OpenCricket authentication, plan, quota, or response errors."""


class OpenCricketClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: int = 30,
        session: requests.Session | None = None,
    ):
        self.base_url = (base_url or settings.opencricket_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.opencricket_api_key
        self.timeout = timeout
        self._session = session or requests.Session()

    def _request(self, endpoint: str, params: dict[str, Any] | None = None, retries: int = 3) -> dict:
        if not self.api_key:
            raise OpenCricketError(
                "OPENCRICKET_API_KEY is not configured. Add it to backend/.env."
            )

        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        last_error: Exception | None = None

        for attempt in range(1, retries + 1):
            try:
                response: Response = self._session.get(
                    url, params=params or {}, headers=headers, timeout=self.timeout
                )
            except requests.RequestException as exc:
                last_error = exc
                logger.warning("OpenCricket network error on %s (%s/%s): %s", endpoint, attempt, retries, exc)
                if attempt < retries:
                    time.sleep(min(2 ** attempt, 8))
                continue

            try:
                payload = response.json()
            except ValueError as exc:
                raise OpenCricketError(
                    f"OpenCricket returned non-JSON data for {endpoint} (HTTP {response.status_code})."
                ) from exc

            if not isinstance(payload, dict):
                raise OpenCricketError(f"Unexpected OpenCricket response type for {endpoint}.")

            if response.status_code == 429:
                error = payload.get("error") or {}
                code = error.get("code", "rate_limited")
                message = error.get("message", "Request quota or rate limit exceeded.")
                if code == "monthly_quota_exceeded":
                    raise OpenCricketError(
                        f"OpenCricket monthly quota exhausted: {message}"
                    )
                if attempt < retries:
                    retry_after = response.headers.get("Retry-After", "2")
                    try:
                        wait = max(1, min(int(retry_after), 60))
                    except ValueError:
                        wait = min(2 ** attempt, 8)
                    logger.warning("OpenCricket rate limited %s; retrying in %ss", endpoint, wait)
                    time.sleep(wait)
                    continue
                raise OpenCricketError(f"OpenCricket rate limit exceeded: {message}")

            if response.status_code >= 500 and response.status_code in _RETRYABLE:
                last_error = OpenCricketError(f"HTTP {response.status_code}")
                if attempt < retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue

            if not response.ok:
                error = payload.get("error") or {}
                code = error.get("code", "http_error")
                message = error.get("message") or response.text[:300]
                if response.status_code == 403 and code == "plan_restriction":
                    raise OpenCricketError(
                        "This data requires the OpenCricket Developer plan. "
                        "Starter only provides matches from the last 12 months. "
                        f"Provider message: {message}"
                    )
                if response.status_code == 401:
                    raise OpenCricketError(
                        "OpenCricket rejected the API key. Check OPENCRICKET_API_KEY in backend/.env."
                    )
                raise OpenCricketError(
                    f"OpenCricket {endpoint} failed (HTTP {response.status_code}, {code}): {message}"
                )

            if "error" in payload:
                error = payload.get("error") or {}
                raise OpenCricketError(
                    f"OpenCricket {error.get('code', 'error')}: {error.get('message', 'Unknown API error')}"
                )
            if "data" not in payload or "meta" not in payload:
                raise OpenCricketError(
                    f"Unexpected OpenCricket envelope for {endpoint}: expected data and meta."
                )
            return payload

        raise OpenCricketError(f"OpenCricket request failed after {retries} attempts: {last_error}")

    @staticmethod
    def extract_data(payload: dict) -> Any:
        return payload.get("data", [])

    def competitions(self) -> dict:
        return self._request("competitions")

    def matches(self, competition: str, season: str, limit: int = 100, cursor: str | None = None) -> dict:
        params: dict[str, Any] = {
            "competition": competition,
            "season": season,
            "limit": min(max(limit, 1), 100),
        }
        if cursor:
            params["cursor"] = cursor
        return self._request("matches", params=params)

    def match(self, match_id: str) -> dict:
        return self._request(f"matches/{match_id}")

    def scorecard(self, match_id: str, innings: int | None = None) -> dict:
        params = {"innings": innings} if innings is not None else None
        return self._request(f"matches/{match_id}/scorecard", params=params)

    def deliveries(
        self,
        match_id: str,
        innings: int = 1,
        over_from: int = 1,
        over_to: int = 500,
        cursor: str | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "innings": innings,
            "over_from": over_from,
            "over_to": over_to,
        }
        if cursor:
            params["cursor"] = cursor
        return self._request(f"matches/{match_id}/deliveries", params=params)

    def iter_matches(self, competition: str, season: str, limit: int = 100):
        """Yield all matches in a season using OpenCricket's opaque cursor."""
        cursor = None
        seen_cursors: set[str] = set()
        while True:
            payload = self.matches(competition, season, limit=limit, cursor=cursor)
            rows = self.extract_data(payload)
            if not isinstance(rows, list):
                raise OpenCricketError("OpenCricket matches.data must be an array.")
            for row in rows:
                yield row
            next_cursor = (payload.get("meta") or {}).get("next_cursor")
            if not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise OpenCricketError("OpenCricket returned a repeated pagination cursor; stopping to avoid a loop.")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
