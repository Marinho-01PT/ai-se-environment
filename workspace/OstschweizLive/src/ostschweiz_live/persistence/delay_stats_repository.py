from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from ostschweiz_live.domain.models import Departure
from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.persistence.database import Database

__all__ = ["DelayStatsRepository"]


# The delay_samples table is owned and created by
# ostschweiz_live.persistence.database:
#
#   delay_samples(
#       departure_id TEXT PRIMARY KEY,
#       station_id TEXT NOT NULL,
#       line TEXT NOT NULL,
#       destination TEXT NOT NULL,
#       planned_departure TEXT NOT NULL,
#       hour_start TEXT NOT NULL,
#       delay_seconds INTEGER,
#       cancelled BOOLEAN NOT NULL,
#       updated_at TEXT NOT NULL
#   )
#
# The repository therefore writes that schema directly and never inspects it at
# runtime. `cancelled` is a real BOOLEAN on Postgres and an INTEGER on SQLite, so
# a Python bool is bound as a parameter and the cancelled filter is applied in
# Python instead of comparing the column with 0 in SQL.

_INSERT_SQL = (
    "INSERT INTO delay_samples ("
    "departure_id, station_id, line, destination, planned_departure, "
    "hour_start, delay_seconds, cancelled, updated_at"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(departure_id) DO UPDATE SET "
    "station_id = excluded.station_id, "
    "line = excluded.line, "
    "destination = excluded.destination, "
    "planned_departure = excluded.planned_departure, "
    "hour_start = excluded.hour_start, "
    "delay_seconds = excluded.delay_seconds, "
    "cancelled = excluded.cancelled, "
    "updated_at = excluded.updated_at"
)

_DELETE_SQL = "DELETE FROM delay_samples WHERE departure_id = ?"

_PURGE_SQL = "DELETE FROM delay_samples WHERE planned_departure < ?"


class DelayStatsRepository:
    """Persist per-departure delay samples and aggregate them per line and hour.

    Exactly one sample row is kept per departure identity, so repeated polls
    update the existing observation instead of creating duplicate statistical
    samples (REQ-016). Cancelled departures and departures without a delay never
    contribute to the returned aggregates (REQ-005, REQ-016). Samples older than
    a cutoff can be removed by the retention job (NFR-009).
    """

    def __init__(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._now = now or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def record_sample(self, departure: Departure) -> None:
        """Record one delay observation for a single departure (REQ-016).

        Thin convenience wrapper around :meth:`record_departures` used by seeding
        code and tests that only have a single departure at hand.
        """
        self.record_departures([departure])

    def record_departures(self, departures: list[Departure]) -> None:
        """Upsert one delay observation per departure identity.

        A departure without a delay value cannot contribute to the statistics,
        so any previously stored sample for that identity is removed. Cancelled
        departures are stored with ``cancelled = True`` and filtered out when the
        aggregates are built, which keeps the row count stable across polls
        (REQ-005, REQ-016).
        """
        observed_iso = DepartureNormalizer.to_utc_iso(self._coerce_utc(self._now()))

        for departure in departures:
            sample_key = self._sample_key(departure)

            if departure.delay_seconds is None:
                self._database.execute(_DELETE_SQL, (sample_key,))
                continue

            planned = self._coerce_utc(departure.planned_departure)
            planned_iso = DepartureNormalizer.to_utc_iso(planned)
            hour_start_iso = DepartureNormalizer.to_utc_iso(self._truncate_hour(planned))

            params: tuple[Any, ...] = (
                sample_key,
                departure.station_id,
                departure.line,
                departure.destination or "",
                planned_iso,
                hour_start_iso,
                int(departure.delay_seconds),
                bool(departure.cancelled),
                observed_iso,
            )
            self._database.execute(_INSERT_SQL, params)

    def hourly_stats(
        self,
        station_id: str | None = None,
        hours: int = 24,
    ) -> list[dict[str, Any]]:
        """Return hourly per-line delay averages for the last ``hours`` hours.

        The window is the closed interval ``[now - hours, now]`` on the planned
        departure time: everything planned before the lower bound and everything
        planned after the current time is excluded, so only departures that have
        actually been due in the last 24 hours contribute to the statistics
        (REQ-016).

        The hour bucket is materialised in Python from the stored ``hour_start``
        column (falling back to the planned departure time) so the SQL stays
        portable between SQLite and Postgres. Cancelled departures and
        departures without a delay value are excluded (REQ-005, REQ-016).
        """
        if not isinstance(hours, int) or hours <= 0:
            hours = 24

        now = self._coerce_utc(self._now())
        cutoff = now - timedelta(hours=hours)
        cutoff_iso = DepartureNormalizer.to_utc_iso(cutoff)
        now_iso = DepartureNormalizer.to_utc_iso(now)

        sql = (
            "SELECT line, hour_start, planned_departure, delay_seconds, cancelled "
            "FROM delay_samples "
            "WHERE planned_departure >= ? AND planned_departure <= ?"
        )
        params: list[Any] = [cutoff_iso, now_iso]

        if station_id:
            sql += " AND station_id = ?"
            params.append(station_id)

        rows = self._database.fetch_all(sql, tuple(params))

        buckets: dict[tuple[str, str], list[int]] = {}
        for row in rows:
            # Filtered in Python: `cancelled` is BOOLEAN on Postgres and INTEGER
            # on SQLite, so a SQL comparison would not be portable (REQ-005).
            if self._as_bool(row.get("cancelled")):
                continue

            delay_raw = row.get("delay_seconds")
            if delay_raw is None:
                continue
            try:
                delay = int(delay_raw)
            except (TypeError, ValueError):
                # Also drops NaN / infinite values that int() refuses.
                continue

            hour = self._hour_start(row)
            if hour is None:
                continue

            hour_start = DepartureNormalizer.to_utc_iso(hour)
            line = str(row.get("line") or "")

            bucket = buckets.get((line, hour_start))
            if bucket is None:
                bucket = [0, 0]
                buckets[(line, hour_start)] = bucket
            bucket[0] += delay
            bucket[1] += 1

        result: list[dict[str, Any]] = []
        for (line, hour_start), (total, count) in buckets.items():
            if count <= 0:
                continue
            average = total / count
            average_value: int | float
            if average.is_integer():
                average_value = int(average)
            else:
                average_value = round(average, 2)
            result.append(
                {
                    "line": line,
                    "hour_start": hour_start,
                    "avg_delay_seconds": average_value,
                    "sample_count": count,
                }
            )

        result.sort(key=lambda item: (item["hour_start"], item["line"]))
        return result

    def purge_before(self, cutoff: datetime) -> int:
        """Delete delay samples older than ``cutoff``.

        Called by RetentionJob with the configurable aggregate retention cutoff,
        e.g. 90 days (NFR-009).
        """
        cutoff_iso = DepartureNormalizer.to_utc_iso(self._coerce_utc(cutoff))
        deleted = self._database.execute(_PURGE_SQL, (cutoff_iso,))
        return int(deleted) if deleted and deleted > 0 else 0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _hour_start(self, row: dict[str, Any]) -> datetime | None:
        """Return the UTC hour bucket of a sample row, preferring hour_start."""
        hour = self._parse_utc(row.get("hour_start"))
        if hour is None:
            planned = self._parse_utc(row.get("planned_departure"))
            if planned is None:
                return None
            hour = planned
        return self._truncate_hour(hour)

    @staticmethod
    def _truncate_hour(value: datetime) -> datetime:
        return value.replace(minute=0, second=0, microsecond=0)

    @staticmethod
    def _sample_key(departure: Departure) -> str:
        key = (departure.departure_id or "").strip()
        if key:
            return key
        return departure.identity_key()

    @staticmethod
    def _as_bool(value: Any) -> bool:
        """Interpret a BOOLEAN/INTEGER cancelled flag from either driver."""
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        return str(value).strip().lower() in {"1", "t", "true", "y", "yes", "on"}

    @staticmethod
    def _coerce_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @classmethod
    def _parse_utc(cls, value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return cls._coerce_utc(value)

        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"

        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return cls._coerce_utc(parsed)
