"""Postgres/SQLite persistence for normalized departures.

The repository is the durable "last known state" of the system (REQ-007,
REQ-012): it deduplicates departures by their natural key (REQ-006), returns
only the rows whose observable state really changed so the ingest service can
fan them out over Redis (REQ-008), serves the upcoming board (REQ-014) and
purges expired rows (NFR-009).

All SQL is written in the portable ``?``-placeholder dialect that
:class:`ostschweiz_live.persistence.database.Database` translates for Postgres.
Timestamps are stored as ISO-8601 UTC strings with a ``Z`` suffix, which keeps
lexicographic ordering identical to chronological ordering on both backends,
and boolean flags are stored as ``0``/``1`` integer flags.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from ostschweiz_live.domain.models import Departure
from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.persistence.database import Database

logger = logging.getLogger(__name__)

__all__ = ["DepartureRepository"]

#: Column list shared by the INSERT and the board SELECT statements.
_COLUMN_LIST: str = (
    "departure_id, station_id, line, destination, planned_departure, "
    "expected_departure, delay_seconds, has_real_time, cancelled, last_success_at, "
    "updated_at"
)

#: Look up the stored row for one deduplication identity (REQ-006).
_SELECT_IDENTITY_SQL: str = (
    "SELECT departure_id, expected_departure, delay_seconds, has_real_time, cancelled "
    "FROM departures "
    "WHERE station_id = ? AND line = ? AND destination = ? AND planned_departure = ?"
)

#: Insert a brand new departure row (REQ-007).
_INSERT_SQL: str = (
    f"INSERT INTO departures ({_COLUMN_LIST}) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

#: Refresh an existing departure row, matched by its natural key (REQ-006).
_UPDATE_SQL: str = (
    "UPDATE departures "
    "SET departure_id = ?, expected_departure = ?, delay_seconds = ?, "
    "has_real_time = ?, cancelled = ?, last_success_at = ?, updated_at = ? "
    "WHERE station_id = ? AND line = ? AND destination = ? AND planned_departure = ?"
)

#: Upcoming board query, served by the (station_id, planned_departure) index (NFR-002).
_SELECT_UPCOMING_SQL: str = (
    f"SELECT {_COLUMN_LIST} FROM departures "
    "WHERE station_id = ? AND planned_departure >= ? "
    "ORDER BY planned_departure ASC, departure_id ASC "
    "LIMIT ?"
)

#: Newest successful poll timestamp of a station (REQ-012).
_SELECT_LAST_SUCCESS_SQL: str = (
    "SELECT MAX(last_success_at) AS last_success_at FROM departures WHERE station_id = ?"
)

#: Retention purge of individual departure records (NFR-009).
_DELETE_BEFORE_SQL: str = "DELETE FROM departures WHERE planned_departure < ?"


class DepartureRepository:
    """Persist normalized departures and serve them back to the read model.

    Args:
        database: Thin SQL facade over Postgres or SQLite.
    """

    def __init__(self, database: Database) -> None:
        self._database = database

    # ------------------------------------------------------------------
    # Write path (ingest service)
    # ------------------------------------------------------------------
    def upsert_departures(self, departures: list[Departure]) -> list[Departure]:
        """Persist ``departures`` idempotently and return the changed ones.

        A departure is identified by ``(station_id, line, destination,
        planned_departure)``; seeing the same departure again updates the
        existing row instead of creating a second one (REQ-006).  Only rows
        whose delay, prognosis (``expected_departure``), cancellation state or
        real-time flag actually changed are returned, so the caller publishes
        nothing for an unchanged poll (REQ-008).  A departure that is seen for
        the first time is always reported as changed.

        A single broken row never takes the rest of the board down, but a
        batch in which *every* row fails is surfaced to the caller as an
        exception so a broken schema or a dead database is never silently
        swallowed.

        Returns:
            The subset of ``departures`` that must be fanned out.

        Raises:
            Exception: The last persistence error when a non-empty batch could
                not be persisted at all.
        """
        changed: list[Departure] = []
        attempted = 0
        failed = 0
        last_error: Exception | None = None

        for departure in departures or []:
            if departure is None:  # defensive: normalizer never yields None
                continue
            attempted += 1
            try:
                if self._upsert_one(departure):
                    changed.append(departure)
            except Exception as exc:  # keep the rest of the board usable
                failed += 1
                last_error = exc
                logger.warning(
                    "Could not persist departure %s of station %s: %s",
                    getattr(departure, "departure_id", "?"),
                    getattr(departure, "station_id", "?"),
                    exc,
                )
                logger.debug("Departure upsert failure", exc_info=True)

        if failed:
            logger.error(
                "Failed to persist %d of %d departures",
                failed,
                attempted,
            )
            if attempted and failed == attempted and last_error is not None:
                # Never hide a total failure: the poll must be reported as failed
                # so the circuit breaker and the operator notice it.
                raise last_error

        logger.debug(
            "Upserted %d departures, %d changed",
            attempted,
            len(changed),
        )
        return changed

    # ------------------------------------------------------------------
    # Read path (API service)
    # ------------------------------------------------------------------
    def find_upcoming(self, station_id: str, limit: int = 30) -> list[Departure]:
        """Return the ``limit`` soonest departures of ``station_id`` (REQ-014).

        Only departures whose planned departure is not in the past are
        returned, sorted ascending by planned departure time.  The query is
        backed by the ``(station_id, planned_departure)`` index (NFR-002).
        """
        if limit <= 0:
            return []

        now_iso = DepartureNormalizer.to_utc_iso(datetime.now(timezone.utc))
        rows = self._database.fetch_all(
            _SELECT_UPCOMING_SQL,
            (station_id, now_iso, int(limit)),
        )

        departures: list[Departure] = []
        for row in rows:
            departure = self._row_to_departure(row)
            if departure is not None:
                departures.append(departure)
        return departures

    def last_success_at(self, station_id: str) -> datetime | None:
        """Return the timestamp of the last successful poll of a station.

        Returns ``None`` when the station has never been ingested; the board
        service turns that into ``is_stale = true`` with a null timestamp
        (REQ-012).
        """
        row = self._database.fetch_one(_SELECT_LAST_SUCCESS_SQL, (station_id,))
        if not row:
            return None
        return self._parse_datetime(row.get("last_success_at"))

    # ------------------------------------------------------------------
    # Retention (NFR-009)
    # ------------------------------------------------------------------
    def purge_before(self, cutoff: datetime) -> int:
        """Delete departure rows planned before ``cutoff`` and return the count.

        Individual departure records live for the configured retention window
        (7 days by default); the hourly aggregates are purged separately by
        :class:`ostschweiz_live.persistence.delay_stats_repository.DelayStatsRepository`.
        """
        cutoff_iso = DepartureNormalizer.to_utc_iso(cutoff)
        deleted = self._database.execute(_DELETE_BEFORE_SQL, (cutoff_iso,))
        if deleted:
            logger.info("Purged %d departures planned before %s", deleted, cutoff_iso)
        return int(deleted or 0)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _upsert_one(self, departure: Departure) -> bool:
        """Update or insert a single departure; return ``True`` if it changed."""
        planned_iso = DepartureNormalizer.to_utc_iso(departure.planned_departure)
        existing = self._find_identity_row(departure, planned_iso)

        if existing is None:
            try:
                self._database.execute(
                    _INSERT_SQL,
                    self._insert_values(departure, planned_iso),
                )
            except Exception:
                # A concurrent writer may have inserted the same identity first.
                if self._find_identity_row(departure, planned_iso) is None:
                    raise
                self._database.execute(
                    _UPDATE_SQL,
                    self._update_values(departure, planned_iso),
                )
            return True

        # Always refresh last_success_at so a quiet but healthy poll does not
        # make the board look stale; only the observable fields decide fan-out.
        self._database.execute(
            _UPDATE_SQL,
            self._update_values(departure, planned_iso),
        )
        return self._row_changed(existing, departure)

    def _find_identity_row(
        self,
        departure: Departure,
        planned_iso: str,
    ) -> dict[str, Any] | None:
        return self._database.fetch_one(
            _SELECT_IDENTITY_SQL,
            (
                departure.station_id,
                departure.line,
                departure.destination,
                planned_iso,
            ),
        )

    def _insert_values(self, departure: Departure, planned_iso: str) -> tuple[Any, ...]:
        return (
            self._departure_id(departure, planned_iso),
            departure.station_id,
            departure.line,
            departure.destination,
            planned_iso,
            self._optional_iso(departure.expected_departure),
            departure.delay_seconds,
            self._flag(departure.has_real_time),
            self._flag(departure.cancelled),
            self._last_success_iso(departure),
            self._now_iso(),
        )

    def _update_values(self, departure: Departure, planned_iso: str) -> tuple[Any, ...]:
        return (
            self._departure_id(departure, planned_iso),
            self._optional_iso(departure.expected_departure),
            departure.delay_seconds,
            self._flag(departure.has_real_time),
            self._flag(departure.cancelled),
            self._last_success_iso(departure),
            self._now_iso(),
            departure.station_id,
            departure.line,
            departure.destination,
            planned_iso,
        )

    @classmethod
    def _row_changed(cls, row: Mapping[str, Any], departure: Departure) -> bool:
        """Return ``True`` when the stored row differs from the new departure.

        Only delay, prognosis, cancellation state and the real-time flag are
        compared: these are the fields a rider can observe, and therefore the
        only ones that justify a Redis publication (REQ-008).
        """
        stored_delay = cls._row_delay(row.get("delay_seconds"))
        if stored_delay != departure.delay_seconds:
            return True

        stored_prognosis = cls._row_iso(row.get("expected_departure"))
        new_prognosis = cls._optional_iso(departure.expected_departure)
        if stored_prognosis != new_prognosis:
            return True

        if cls._as_bool(row.get("cancelled")) != bool(departure.cancelled):
            return True

        if cls._as_bool(row.get("has_real_time")) != bool(departure.has_real_time):
            return True

        return False

    def _row_to_departure(self, row: Mapping[str, Any]) -> Departure | None:
        planned = self._parse_datetime(row.get("planned_departure"))
        if planned is None:
            logger.warning(
                "Skipping stored departure without a usable planned time: %r",
                row.get("departure_id"),
            )
            return None

        station_id = self._text(row.get("station_id"))
        line = self._text(row.get("line"))
        destination = self._text(row.get("destination"))
        departure_id = self._text(row.get("departure_id"))
        if not departure_id:
            departure_id = f"{station_id}|{line}|{destination}|{DepartureNormalizer.to_utc_iso(planned)}"

        return Departure(
            departure_id=departure_id,
            station_id=station_id,
            line=line,
            destination=destination,
            planned_departure=planned,
            expected_departure=self._parse_datetime(row.get("expected_departure")),
            delay_seconds=self._row_delay(row.get("delay_seconds")),
            has_real_time=self._as_bool(row.get("has_real_time")),
            cancelled=self._as_bool(row.get("cancelled")),
            last_success_at=self._parse_datetime(row.get("last_success_at")),
        )

    # -- small value converters -----------------------------------------
    @staticmethod
    def _departure_id(departure: Departure, planned_iso: str) -> str:
        departure_id = (departure.departure_id or "").strip()
        if departure_id:
            return departure_id
        return (
            f"{departure.station_id}|{departure.line}|"
            f"{departure.destination}|{planned_iso}"
        )

    @staticmethod
    def _now_iso() -> str:
        """Current UTC time as the single ``Z``-suffixed ISO-8601 string."""
        return DepartureNormalizer.to_utc_iso(datetime.now(timezone.utc))

    @staticmethod
    def _optional_iso(value: datetime | None) -> str | None:
        if value is None:
            return None
        return DepartureNormalizer.to_utc_iso(value)

    @classmethod
    def _last_success_iso(cls, departure: Departure) -> str:
        """Return the poll timestamp, falling back to now (column is NOT NULL)."""
        last_success = departure.last_success_at or datetime.now(timezone.utc)
        if last_success.tzinfo is None:
            last_success = last_success.replace(tzinfo=timezone.utc)
        return DepartureNormalizer.to_utc_iso(last_success)

    @staticmethod
    def _flag(value: bool) -> int:
        """Store boolean flags as portable 0/1 integers."""
        return 1 if value else 0

    @staticmethod
    def _text(value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, (int, float)):
            return value != 0
        return str(value).strip().lower() in {"1", "t", "true", "yes", "y"}

    @classmethod
    def _row_delay(cls, value: Any) -> int | None:
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            logger.warning("Ignoring non-numeric delay value %r", value)
            return None

    @classmethod
    def _row_iso(cls, value: Any) -> str | None:
        parsed = cls._parse_datetime(value)
        if parsed is None:
            return None
        return DepartureNormalizer.to_utc_iso(parsed)

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        """Parse a stored timestamp (ISO text or native datetime) into UTC."""
        if value is None:
            return None
        if isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip()
            if not text:
                return None
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                logger.warning("Ignoring unparsable timestamp %r", value)
                return None

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
