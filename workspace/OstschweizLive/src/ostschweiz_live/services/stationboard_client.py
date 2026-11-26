"""HTTP client for the external stationboard API.

Requirement coverage:
- REQ-001: exactly one HTTP request per configured station and poll cycle; the
  client never issues additional requests on its own.
- REQ-002: every request is aborted after ``timeout_seconds`` (default 10 s) and
  the failure is surfaced as :class:`StationboardUnavailable`, so the caller
  (``BackoffCircuitBreaker`` / ``IngestService``) counts it as a failed attempt.
- REQ-009 / REQ-010: the client deliberately performs **no** retries. Backoff
  with jitter and the per-station circuit breaker live in
  :class:`ostschweiz_live.services.backoff_circuit_breaker.BackoffCircuitBreaker`;
  mixing retries into the client would hide the failure count from the breaker.
- REQ-030 / REQ-032: ``base_url`` and the underlying ``httpx`` client are
  injectable, so recorded fixtures and chaos scenarios can be served by a local
  mock server without any internet access.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

#: Public endpoint of the Swiss public-transport open data API.
DEFAULT_BASE_URL = "https://transport.opendata.ch/v1/stationboard"

#: Hard request deadline in seconds (REQ-002).
DEFAULT_TIMEOUT_SECONDS: float = 10.0

#: How many entries to ask the upstream API for. The board only shows 30
#: upcoming departures (REQ-014), a slightly larger window keeps the board
#: filled even when a few entries are already in the past.
DEFAULT_LIMIT: int = 40

DEFAULT_HEADERS: dict[str, str] = {
    "Accept": "application/json",
    "User-Agent": "OstschweizLive/1.0 (ingest-service)",
}


class StationboardUnavailable(Exception):
    """Raised when a stationboard request cannot be fulfilled.

    The exception is raised for non-2xx responses, for requests that exceed the
    10 second deadline (REQ-002) and for transport level failures. It is the
    single failure type the circuit breaker and the ingest loop react to
    (REQ-009, REQ-010, REQ-032).
    """

    def __init__(self, message: str, station_id: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.station_id = station_id

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"StationboardUnavailable({self.message!r}, station_id={self.station_id!r})"


class StationboardClient:
    """Calls the external stationboard API and returns the raw departures.

    The client is intentionally thin: it performs one request, enforces the
    10 second timeout and either returns the raw ``stationboard`` entries or
    raises :class:`StationboardUnavailable`. Normalization happens in
    :class:`ostschweiz_live.domain.normalizer.DepartureNormalizer`.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        limit: int = DEFAULT_LIMIT,
        client: Optional[httpx.AsyncClient] = None,
        sync_client: Optional[httpx.Client] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        """Create a client.

        Args:
            base_url: Stationboard endpoint. Override it to point at a mock
                server in integration and chaos tests (REQ-030, REQ-032).
            timeout_seconds: Per-request deadline, 10 s in production (REQ-002).
            limit: Number of upstream entries to request.
            client: Optional pre-configured ``httpx.AsyncClient``. When given,
                the client is reused and never closed by this object (tests
                usually inject a client bound to a mock transport).
            sync_client: Optional pre-configured ``httpx.Client`` used by
                :meth:`fetch_stationboard_sync`.
            headers: Extra headers merged over :data:`DEFAULT_HEADERS`.
        """
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self.limit = limit
        self._client = client
        self._sync_client = sync_client
        self._headers = dict(DEFAULT_HEADERS)
        if headers:
            self._headers.update(headers)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    async def fetch_stationboard(self, upstream_id: str) -> list[dict[str, Any]]:
        """Fetch the raw stationboard entries for ``upstream_id``.

        Args:
            upstream_id: Upstream station identifier (e.g. ``"gss"``).

        Returns:
            The raw departure dictionaries as delivered by the upstream API.

        Raises:
            StationboardUnavailable: On timeout (REQ-002), non-2xx status,
                transport error or malformed payload.
        """
        self._require_station_id(upstream_id)

        client = self._client
        created = client is None
        if client is None:
            client = httpx.AsyncClient(headers=self._headers, timeout=self._build_timeout())
        try:
            logger.debug(
                "Requesting stationboard for station %s from %s", upstream_id, self.base_url
            )
            try:
                response = await client.get(
                    self.base_url,
                    params=self._build_params(upstream_id),
                    timeout=self._build_timeout(),
                )
            except httpx.TimeoutException as exc:
                # REQ-002: the request is aborted after the deadline.
                raise StationboardUnavailable(
                    f"stationboard request for station {upstream_id!r} timed out after "
                    f"{self.timeout_seconds:g} s",
                    station_id=upstream_id,
                ) from exc
            except httpx.HTTPError as exc:
                raise StationboardUnavailable(
                    f"stationboard request for station {upstream_id!r} failed: {exc}",
                    station_id=upstream_id,
                ) from exc
            except OSError as exc:
                raise StationboardUnavailable(
                    f"stationboard request for station {upstream_id!r} failed: {exc}",
                    station_id=upstream_id,
                ) from exc
            return self._parse_response(response, upstream_id)
        finally:
            if created:
                await client.aclose()

    def fetch_stationboard_sync(self, upstream_id: str) -> list[dict[str, Any]]:
        """Blocking variant of :meth:`fetch_stationboard`.

        Used by offline tests and tooling that drives the client without an
        event loop. It shares parameter building and response parsing with the
        asynchronous implementation.
        """
        self._require_station_id(upstream_id)

        client = self._sync_client
        created = client is None
        if client is None:
            client = httpx.Client(headers=self._headers, timeout=self._build_timeout())
        try:
            try:
                response = client.get(
                    self.base_url,
                    params=self._build_params(upstream_id),
                    timeout=self._build_timeout(),
                )
            except httpx.TimeoutException as exc:
                raise StationboardUnavailable(
                    f"stationboard request for station {upstream_id!r} timed out after "
                    f"{self.timeout_seconds:g} s",
                    station_id=upstream_id,
                ) from exc
            except httpx.HTTPError as exc:
                raise StationboardUnavailable(
                    f"stationboard request for station {upstream_id!r} failed: {exc}",
                    station_id=upstream_id,
                ) from exc
            except OSError as exc:
                raise StationboardUnavailable(
                    f"stationboard request for station {upstream_id!r} failed: {exc}",
                    station_id=upstream_id,
                ) from exc
            return self._parse_response(response, upstream_id)
        finally:
            if created:
                client.close()

    async def aclose(self) -> None:
        """Close the injected asynchronous client, if this object owns it."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def close(self) -> None:
        """Close the injected synchronous client, if this object owns it."""
        if self._sync_client is not None:
            self._sync_client.close()
            self._sync_client = None

    async def __aenter__(self) -> "StationboardClient":  # pragma: no cover - convenience
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:  # pragma: no cover
        await self.aclose()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _build_timeout(self) -> httpx.Timeout:
        """Return the per-request timeout used for every call (REQ-002)."""
        return httpx.Timeout(self.timeout_seconds)

    def _build_params(self, upstream_id: str) -> dict[str, Any]:
        """Build the query parameters for the stationboard endpoint."""
        return {"station": upstream_id, "limit": self.limit}

    @staticmethod
    def _require_station_id(upstream_id: str) -> None:
        if upstream_id is None or not str(upstream_id).strip():
            raise StationboardUnavailable(
                "stationboard request requires a non-empty station id",
                station_id="" if upstream_id is None else str(upstream_id),
            )

    def _parse_response(self, response: httpx.Response, upstream_id: str) -> list[dict[str, Any]]:
        """Validate the HTTP response and extract the raw departure entries."""
        status_code = response.status_code
        if status_code < 200 or status_code >= 300:
            raise StationboardUnavailable(
                f"stationboard request for station {upstream_id!r} returned HTTP {status_code}",
                station_id=upstream_id,
            )

        try:
            payload = response.json()
        except ValueError as exc:  # includes json.JSONDecodeError
            raise StationboardUnavailable(
                f"stationboard response for station {upstream_id!r} was not valid JSON",
                station_id=upstream_id,
            ) from exc

        entries = self._extract_entries(payload, upstream_id)
        logger.debug(
            "Stationboard for station %s returned %d raw entries", upstream_id, len(entries)
        )
        return entries

    @staticmethod
    def _extract_entries(payload: Any, upstream_id: str) -> list[dict[str, Any]]:
        """Pull the list of raw departures out of the upstream payload.

        The public API wraps the entries in ``{"stationboard": [...]}``. Plain
        lists (and a few alternative keys used by mock servers) are accepted as
        well so recorded fixtures can be replayed unchanged.
        """
        if isinstance(payload, list):
            raw_entries: Any = payload
        elif isinstance(payload, dict):
            raw_entries = None
            for key in ("stationboard", "departures", "entries"):
                if key in payload:
                    raw_entries = payload[key]
                    break
            if raw_entries is None:
                raise StationboardUnavailable(
                    f"stationboard response for station {upstream_id!r} has no 'stationboard' field",
                    station_id=upstream_id,
                )
        else:
            raise StationboardUnavailable(
                f"stationboard response for station {upstream_id!r} has an unexpected shape",
                station_id=upstream_id,
            )

        if raw_entries is None:
            # An explicit null is treated as "no departures right now".
            return []
        if not isinstance(raw_entries, list):
            raise StationboardUnavailable(
                f"stationboard response for station {upstream_id!r} has an unexpected shape",
                station_id=upstream_id,
            )
        return [entry for entry in raw_entries if isinstance(entry, dict)]
