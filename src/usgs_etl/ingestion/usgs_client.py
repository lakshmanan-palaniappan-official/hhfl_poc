
"""USGS FDSN Earthquake API client.

Supports:
    - Historical extraction
    - Incremental updates
    - Deleted-event retrieval
    - GeoJSON pagination
    - Retry handling and response validation

This module does not write data to ADLS or Spark.
"""

from __future__ import annotations

import json
import logging
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LOGGER = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://earthquake.usgs.gov/fdsnws/event/1"
DEFAULT_TIMEOUT_SECONDS = 60
DEFAULT_PAGE_SIZE = 1_000
DEFAULT_MAX_RETRIES = 5

MAX_API_PAGE_SIZE = 20_000
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

RESERVED_QUERY_PARAMETERS = {
    "format",
    "starttime",
    "endtime",
    "updatedafter",
    "includedeleted",
    "limit",
    "offset",
    "orderby",
}


class USGSAPIError(RuntimeError):
    """Raised when a USGS API request fails."""


class USGSClient:
    """Client for the USGS FDSN Event Web Service."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        page_size: int = DEFAULT_PAGE_SIZE,
        user_agent: str = "usgs-earthquake-datalab-poc/1.0",
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")

        if max_retries < 0:
            raise ValueError("max_retries cannot be negative")

        if not 1 <= page_size <= MAX_API_PAGE_SIZE:
            raise ValueError(
                f"page_size must be between 1 and {MAX_API_PAGE_SIZE}"
            )

        if not base_url.startswith(("https://", "http://")):
            raise ValueError("base_url must use HTTP or HTTPS")

        if not user_agent.strip():
            raise ValueError("user_agent cannot be empty")

        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.page_size = page_size
        self.user_agent = user_agent

    @staticmethod
    def _validate_timestamp(value: str, name: str) -> datetime:
        """Validate an ISO-8601 timestamp and return its UTC value."""
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty ISO-8601 timestamp")

        try:
            parsed = datetime.fromisoformat(
                value.strip().replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError(
                f"{name} must be a valid ISO-8601 timestamp: {value}"
            ) from exc

        if parsed.tzinfo is None:
            raise ValueError(f"{name} must include a timezone")

        return parsed.astimezone(timezone.utc)

    @classmethod
    def _validate_window(
        cls,
        starttime: str,
        endtime: str,
        updatedafter: str | None = None,
    ) -> None:
        """Validate extraction timestamps and their ordering."""
        start = cls._validate_timestamp(starttime, "starttime")
        end = cls._validate_timestamp(endtime, "endtime")

        if start >= end:
            raise ValueError("endtime must be later than starttime")

        if updatedafter is not None:
            cls._validate_timestamp(updatedafter, "updatedafter")

    @staticmethod
    def _retry_delay(
        attempt: int,
        retry_after: str | None = None,
    ) -> float:
        """Calculate retry delay using Retry-After or exponential backoff."""
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), 120.0))
            except ValueError:
                try:
                    retry_time = parsedate_to_datetime(retry_after)

                    if retry_time.tzinfo is None:
                        retry_time = retry_time.replace(tzinfo=timezone.utc)

                    delay = (
                        retry_time - datetime.now(timezone.utc)
                    ).total_seconds()

                    return max(0.0, min(delay, 120.0))
                except (TypeError, ValueError, OverflowError):
                    LOGGER.warning(
                        "Ignoring invalid Retry-After header: %s",
                        retry_after,
                    )

        return min(2**attempt, 60) + random.uniform(0, 1)

    @staticmethod
    def _encode_parameters(params: dict[str, Any]) -> str:
        """Encode query parameters while normalizing Boolean values."""
        normalized = {
            key: (
                str(value).lower()
                if isinstance(value, bool)
                else value
            )
            for key, value in params.items()
            if value is not None
        }

        return urlencode(normalized, doseq=True)

    def _request(
        self,
        endpoint: str,
        params: dict[str, Any],
        accept: str,
    ) -> bytes:
        """Execute an HTTP GET request with retry handling."""
        if endpoint not in {"query", "count"}:
            raise ValueError(f"Unsupported USGS endpoint: {endpoint}")

        query = self._encode_parameters(params)
        url = f"{self.base_url}/{endpoint}?{query}"

        request = Request(
            url,
            headers={
                "Accept": accept,
                "User-Agent": self.user_agent,
            },
            method="GET",
        )

        for attempt in range(self.max_retries + 1):
            try:
                with urlopen(
                    request,
                    timeout=self.timeout_seconds,
                ) as response:
                    return response.read()

            except HTTPError as exc:
                if exc.code not in RETRYABLE_STATUS_CODES:
                    body = exc.read().decode(
                        "utf-8",
                        errors="replace",
                    )

                    raise USGSAPIError(
                        f"USGS returned HTTP {exc.code}: {body[:1000]}"
                    ) from exc

                if attempt >= self.max_retries:
                    raise USGSAPIError(
                        f"USGS returned HTTP {exc.code} after "
                        f"{attempt + 1} attempts"
                    ) from exc

                retry_after = (
                    exc.headers.get("Retry-After")
                    if exc.headers
                    else None
                )

                delay = self._retry_delay(attempt, retry_after)

                LOGGER.warning(
                    "USGS HTTP %s. Retry %s/%s in %.1f seconds",
                    exc.code,
                    attempt + 1,
                    self.max_retries,
                    delay,
                )

                time.sleep(delay)

            except (URLError, TimeoutError, OSError) as exc:
                if attempt >= self.max_retries:
                    raise USGSAPIError(
                        f"USGS request failed after "
                        f"{attempt + 1} attempts: {exc}"
                    ) from exc

                delay = self._retry_delay(attempt)

                LOGGER.warning(
                    "USGS connection error. Retry %s/%s in %.1f seconds: %s",
                    attempt + 1,
                    self.max_retries,
                    delay,
                    exc,
                )

                time.sleep(delay)

        raise USGSAPIError("USGS request failed unexpectedly")

    @staticmethod
    def _validate_extra_params(extra_params: dict[str, Any]) -> None:
        """Prevent additional parameters from overriding standard filters."""
        conflicts = RESERVED_QUERY_PARAMETERS.intersection(extra_params)

        if conflicts:
            raise ValueError(
                "Do not override standard USGS query parameters through "
                f"extra_params: {sorted(conflicts)}"
            )

    def count_events(
        self,
        *,
        starttime: str,
        endtime: str,
        updatedafter: str | None = None,
        include_deleted: bool = False,
        **extra_params: Any,
    ) -> int:
        """Return the number of matching events from the count endpoint."""
        self._validate_window(starttime, endtime, updatedafter)
        self._validate_extra_params(extra_params)

        params = {
            "format": "text",
            "starttime": starttime,
            "endtime": endtime,
            "updatedafter": updatedafter,
            "includedeleted": include_deleted,
            **extra_params,
        }

        response = self._request(
            "count",
            params,
            accept="text/plain",
        )

        try:
            count_text = response.decode("utf-8").strip()
            count = int(count_text)
        except (ValueError, UnicodeDecodeError) as exc:
            raise USGSAPIError(
                "USGS count endpoint returned an invalid response"
            ) from exc

        if count < 0:
            raise USGSAPIError("USGS returned a negative event count")

        return count

    def fetch_page(
        self,
        *,
        starttime: str,
        endtime: str,
        offset: int = 1,
        limit: int | None = None,
        updatedafter: str | None = None,
        include_deleted: bool = False,
        orderby: str = "time-asc",
        **extra_params: Any,
    ) -> dict[str, Any]:
        """Fetch one page of earthquake events as GeoJSON."""
        self._validate_window(starttime, endtime, updatedafter)
        self._validate_extra_params(extra_params)

        if not isinstance(offset, int) or isinstance(offset, bool):
            raise ValueError("offset must be an integer")

        if offset < 1:
            raise ValueError("offset must be at least 1")

        effective_limit = (
            self.page_size if limit is None else limit
        )

        if (
            not isinstance(effective_limit, int)
            or isinstance(effective_limit, bool)
            or not 1 <= effective_limit <= MAX_API_PAGE_SIZE
        ):
            raise ValueError(
                f"limit must be between 1 and {MAX_API_PAGE_SIZE}"
            )

        if not isinstance(orderby, str) or not orderby.strip():
            raise ValueError("orderby must be a non-empty string")

        params = {
            "format": "geojson",
            "starttime": starttime,
            "endtime": endtime,
            "orderby": orderby,
            "limit": effective_limit,
            "offset": offset,
            "updatedafter": updatedafter,
            "includedeleted": include_deleted,
            **extra_params,
        }

        response = self._request(
            "query",
            params,
            accept="application/geo+json, application/json",
        )

        try:
            payload = json.loads(response.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise USGSAPIError("USGS returned invalid JSON") from exc

        if not isinstance(payload, dict):
            raise USGSAPIError("Unexpected USGS response structure")

        if payload.get("type") != "FeatureCollection":
            raise USGSAPIError(
                "USGS response is not a GeoJSON FeatureCollection"
            )

        features = payload.get("features")

        if not isinstance(features, list):
            raise USGSAPIError(
                "USGS response does not contain a valid features array"
            )

        for index, feature in enumerate(features):
            if not isinstance(feature, dict):
                raise USGSAPIError(
                    f"Invalid GeoJSON feature at index {index}"
                )

            if feature.get("type") != "Feature":
                raise USGSAPIError(
                    f"Unexpected GeoJSON object at feature index {index}"
                )

            if not isinstance(feature.get("properties"), dict):
                raise USGSAPIError(
                    f"Feature at index {index} has invalid properties"
                )

        return payload

    def iter_pages(
        self,
        *,
        starttime: str,
        endtime: str,
        updatedafter: str | None = None,
        include_deleted: bool = False,
        **extra_params: Any,
    ) -> Iterator[dict[str, Any]]:
        """Yield all GeoJSON response pages for a query."""
        self._validate_window(starttime, endtime, updatedafter)

        offset = 1
        page_number = 0

        while True:
            page_number += 1

            payload = self.fetch_page(
                starttime=starttime,
                endtime=endtime,
                offset=offset,
                limit=self.page_size,
                updatedafter=updatedafter,
                include_deleted=include_deleted,
                **extra_params,
            )

            features = payload["features"]
            returned_count = len(features)

            LOGGER.info(
                "USGS page=%s offset=%s returned=%s",
                page_number,
                offset,
                returned_count,
            )

            if returned_count == 0:
                break

            yield payload

            offset += returned_count

            if returned_count < self.page_size:
                break

    def iter_events(
        self,
        *,
        starttime: str,
        endtime: str,
        updatedafter: str | None = None,
        include_deleted: bool = False,
        **extra_params: Any,
    ) -> Iterator[dict[str, Any]]:
        """Yield individual GeoJSON event features across all pages."""
        for page in self.iter_pages(
            starttime=starttime,
            endtime=endtime,
            updatedafter=updatedafter,
            include_deleted=include_deleted,
            **extra_params,
        ):
            yield from page["features"]

    def fetch_geojson(
        self,
        *,
        starttime: str,
        endtime: str,
        updatedafter: str | None = None,
        include_deleted: bool = False,
        **extra_params: Any,
    ) -> dict[str, Any]:
        """Fetch all pages into one FeatureCollection.

        Use iter_pages instead for large historical loads to limit memory use.
        """
        features = list(
            self.iter_events(
                starttime=starttime,
                endtime=endtime,
                updatedafter=updatedafter,
                include_deleted=include_deleted,
                **extra_params,
            )
        )

        return {
            "type": "FeatureCollection",
            "metadata": {
                "generated": int(
                    datetime.now(timezone.utc).timestamp() * 1000
                ),
                "count": len(features),
                "url": f"{self.base_url}/query",
            },
            "features": features,
        }
