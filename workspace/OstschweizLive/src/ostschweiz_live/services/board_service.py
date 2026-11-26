"""Read model used by the REST API and by the WebSocket snapshots.

``DepartureBoardService`` answers the read-only queries of the public monitor:
the configured station list (REQ-013), the upcoming departure board of one
station including the staleness information (REQ-012, REQ-014), the rejection
of unknown station ids (REQ-015) and the hourly delay statistics (REQ-016).

The service never calls the external transport API: it only reads from
Postgres, which is why every REST endpoint keeps answering HTTP 200 with the
last known board while the upstream is down (NFR-004).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from ostschweiz_live.domain.models import Departure, Station
from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.domain.station_config import StationConfig, UnknownStationError
from ostschweiz_live.persistence.delay_stats_repository import DelayStatsRepository
from ostschweiz_live.persistence.departure_repository import DepartureRepository

logger = logging.getLogger(__name__)

__all__ = ["BOARD_LIMIT", "STALE_AFTER_SECONDS", "DepartureBoardService"]

#: The departure board shows the next 30 upcoming departures (REQ-014).
BOARD_LIMIT: int = 30

#: A board older than 90 seconds is reported as stale (REQ-012).
STALE_AFTER_SECONDS: int = 90

#: Delay statistics cover the last 24 hours (REQ-016).
DEFAULT_STATS_HOURS: int = 24

#: Upper bound for the ``hours`` query parameter so a single request cannot
#: ask for an unbounded aggregation window.
MAX_STATS_HOURS: int = 24 * 7


def _parse_datetime(value: Any) -> datetime | None:
    """Parse a ``datetime`` or an ISO-8601 string into a datetime."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


def _utc_iso(value: Any) -> str | None:
    """Serialize a datetime (or ISO string) as UTC ISO-8601 with a 'Z' (REQ-003)."""
    parsed = _parse_datetime(value)
    if parsed is None:
        return None
    return DepartureNormalizer.to_utc_iso(parsed)


class DepartureBoardService:
    """Implements the REST read model for stations, boards and statistics.

    The service is intentionally thin and stateless: every call reads the
    durable Postgres read model through the repositories, so an upstream
    outage has no effect on the answers (REQ-012, NFR-004).
    """

    def __init__(
        self,
        station_config: StationConfig,
        departure_repository: DepartureRepository,
        delay_stats_repository: DelayStatsRepository,
        normalizer: DepartureNormalizer | None = None,
        *,
        board_limit: int = BOARD_LIMIT,
        stale_after_seconds: int = STALE_AFTER_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.station_config = station_config
        self.departure_repository = departure_repository
        self.delay_stats_repository = delay_stats_repository
        self.normalizer = normalizer if normalizer is not None else DepartureNormalizer()
        self.board_limit = max(1, int(board_limit))
        self.stale_after_seconds = max(0, int(stale_after_seconds))
        self._now = now if now is not None else (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------
    # Stations (REQ-013)
    # ------------------------------------------------------------------
    def list_stations(self) -> list[Station]:
        """Return all configured stations (REQ-013)."""
        return self.station_config.list_stations()

    def station_exists(self, station_id: str) -> bool:
        """Return ``True`` when ``station_id`` is part of the configuration (REQ-015)."""
        if not station_id:
            return False
        try:
            self.station_config.get_station(station_id)
        except (UnknownStationError, KeyError):
            return False
        return True

    # ------------------------------------------------------------------
    # Departure board (REQ-012, REQ-014, REQ-015)
    # ------------------------------------------------------------------
    def get_departures(self, station_id: str, limit: int | None = None) -> dict[str, Any]:
        """Return the upcoming departure board of one station.

        The payload contains the 30 soonest upcoming departures sorted
        ascending by planned departure time (REQ-014) plus the timestamp of
        the last successful poll and the ``is_stale`` flag (REQ-012).

        Raises:
            UnknownStationError: when ``station_id`` is not configured
                (REQ-015); the REST router translates this into HTTP 404.
        """
        station = self.station_config.get_station(station_id)
        effective_limit = self.board_limit if limit is None else max(1, int(limit))

        departures = self._load_board(station.id, effective_limit)
        last_success = self._last_success_at(station.id, departures)
        stale = self.is_stale(last_success)
        last_success_iso = _utc_iso(last_success)

        items = [self._departure_payload(departure, last_success_iso, stale) for departure in departures]
        return {
            "station_id": station.id,
            "station_name": station.name,
            "departures": items,
            "last_success_at": last_success_iso,
            "is_stale": stale,
        }

    def is_stale(self, last_success_at: datetime | None) -> bool:
        """Return ``True`` when the board is older than the 90 s threshold (REQ-012).

        A station that has never been polled successfully has no last success
        timestamp and is therefore always considered stale.
        """
        if last_success_at is None:
            return True
        reference = self._now()
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=timezone.utc)
        observed = last_success_at
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        age_seconds = (reference - observed).total_seconds()
        return age_seconds > self.stale_after_seconds

    # ------------------------------------------------------------------
    # Delay statistics (REQ-016)
    # ------------------------------------------------------------------
    def get_delay_stats(self, station_id: str | None = None, hours: int = DEFAULT_STATS_HOURS) -> list[dict[str, Any]]:
        """Return hourly per-line delay aggregates for the last ``hours`` hours.

        Cancelled departures and departures without a delay value never reach
        the aggregate because the repository already excludes them (REQ-005,
        REQ-016). Unknown station ids yield an empty list so the statistics
        endpoint never fails for a read-only client.
        """
        window = self._clamp_hours(hours)
        station_filter = station_id.strip() if isinstance(station_id, str) else None
        if station_filter is not None:
            if not station_filter:
                station_filter = None
            elif not self.station_exists(station_filter):
                logger.debug("Delay stats requested for unknown station %r", station_id)
                return []

        try:
            raw_stats = self.delay_stats_repository.hourly_stats(station_filter, window)
        except TypeError:  # pragma: no cover - defensive against keyword-only repos
            raw_stats = self.delay_stats_repository.hourly_stats(station_id=station_filter, hours=window)

        entries: list[dict[str, Any]] = []
        for raw in raw_stats or []:
            payload = self._stat_payload(raw)
            if payload is not None:
                entries.append(payload)
        entries.sort(key=lambda item: (item["hour_start"], item["line"]))
        return entries

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _load_board(self, station_id: str, limit: int) -> list[Departure]:
        """Load, defensively sort and cap the upcoming departures (REQ-014)."""
        departures = self.departure_repository.find_upcoming(station_id, limit)
        ordered = [departure for departure in departures or [] if departure is not None]
        ordered.sort(key=self._sort_key)
        return ordered[:limit]

    def _last_success_at(self, station_id: str, departures: list[Departure]) -> datetime | None:
        """Return the timestamp of the last successful poll for the station (REQ-012)."""
        last_success = self.departure_repository.last_success_at(station_id)
        if last_success is not None:
            return last_success
        candidates = [departure.last_success_at for departure in departures if departure.last_success_at is not None]
        if not candidates:
            return None
        return max(candidates, key=self._aware)

    def _departure_payload(self, departure: Departure, last_success_iso: str | None, stale: bool) -> dict[str, Any]:
        """Build one departure item of the board (REQ-014)."""
        expected = departure.expected_departure
        return {
            "departure_id": departure.departure_id,
            "station_id": departure.station_id,
            "line": departure.line,
            "destination": departure.destination,
            "planned_departure": _utc_iso(departure.planned_departure),
            "expected_departure": _utc_iso(expected) if expected is not None else None,
            "delay_seconds": departure.delay_seconds,
            "has_real_time": bool(departure.has_real_time),
            "cancelled": bool(departure.cancelled),
            "last_success_at": last_success_iso,
            "is_stale": stale,
        }

    def _stat_payload(self, entry: Mapping[str, Any]) -> dict[str, Any] | None:
        """Normalize one repository statistics row for the REST payload (REQ-016)."""
        if not isinstance(entry, Mapping):
            return None
        line = self._text(entry.get("line"))
        if not line:
            return None
        hour_start = _utc_iso(entry.get("hour_start") or entry.get("hour") or entry.get("bucket_start"))
        if hour_start is None:
            return None
        average = self._average(entry.get("avg_delay_seconds", entry.get("average_delay", entry.get("avg_delay"))))
        if average is None:
            return None
        payload: dict[str, Any] = {
            "line": line,
            "hour_start": hour_start,
            "avg_delay_seconds": average,
            "sample_count": self._count(entry.get("sample_count", entry.get("samples"))),
        }
        station_value = self._text(entry.get("station_id"))
        if station_value:
            payload["station_id"] = station_value
        return payload

    @staticmethod
    def _average(value: Any) -> float | int | None:
        """Coerce a stored average into a JSON friendly number."""
        if value is None:
            return None
        try:
            average = float(value)
        except (TypeError, ValueError):
            return None
        if average != average:  # NaN guard
            return None
        rounded = round(average)
        if abs(average - rounded) < 1e-9:
            return int(rounded)
        return round(average, 3)

    @staticmethod
    def _count(value: Any) -> int:
        """Coerce a stored sample count into a non-negative integer."""
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _text(value: Any) -> str:
        """Return a trimmed string for a possibly missing value."""
        if value is None:
            return ""
        return str(value).strip()

    @staticmethod
    def _clamp_hours(hours: Any) -> int:
        """Clamp the requested aggregation window to a sane range (REQ-016)."""
        try:
            window = int(hours)
        except (TypeError, ValueError):
            window = DEFAULT_STATS_HOURS
        return max(1, min(window, MAX_STATS_HOURS))

    @classmethod
    def _sort_key(cls, departure: Departure) -> datetime:
        """Sort key that tolerates naive timestamps read back from the database."""
        return cls._aware(departure.planned_departure)

    @staticmethod
    def _aware(value: datetime) -> datetime:
        """Return ``value`` as a UTC aware datetime."""
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
