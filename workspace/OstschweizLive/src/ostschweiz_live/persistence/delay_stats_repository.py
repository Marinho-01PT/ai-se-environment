from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from ostschweiz_live.domain.models import Departure
from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.persistence.database import Database


class DelayStatsRepository:
    """Persist per-departure delay samples and aggregate them per line and hour.

    The repository keeps one sample per departure identity so repeated polls update
    the existing observation instead of creating duplicate statistical samples.
    Cancelled and delay-less departures never contribute to the returned aggregates
    (REQ-005, REQ-016). Samples older than a cutoff can be removed by the retention
    job (NFR-009).
    """

    _PRIMARY_TABLE = "delay_samples"
    _FALLBACK_TABLE = "delay_samples_repository"
    _KEY_CANDIDATES = ("departure_id", "sample_id", "id")
    _REQUIRED_COLUMNS = (
        "station_id",
        "line",
        "planned_departure",
        "delay_seconds",
    )

    def __init__(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._table = self._PRIMARY_TABLE
        self._columns: set[str] = set()
        self._key_column = "departure_id"
        self._has_cancelled = False
        self._has_observed_at = False
        self._has_destination = False
        self._insert_sql = ""
        self._delete_sql = ""

        self._ensure_schema()
        self._configure_columns()

    # ------------------------------------------------------------------
    # Schema / metadata helpers
    # ------------------------------------------------------------------
    def _ensure_schema(self) -> None:
        """Create the delay sample table if the database did not create it yet."""
        self._create_table(self._table)

    def _create_table(self, table: str) -> None:
        try:
            self._database.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                "departure_id TEXT PRIMARY KEY, "
                "station_id TEXT NOT NULL, "
                "line TEXT NOT NULL, "
                "planned_departure TEXT NOT NULL, "
                "delay_seconds INTEGER, "
                "cancelled INTEGER NOT NULL DEFAULT 0, "
                "observed_at TEXT NOT NULL"
                ")"
            )
            self._database.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_station_planned "
                f"ON {table} (station_id, planned_departure)"
            )
        except Exception:
            # A concurrent process may be creating the same schema. If the table
            # really does not exist, _configure_columns falls back to the
            # repository-owned table below.
            pass

    def _configure_columns(self) -> None:
        """Inspect the actual table and build portable insert/delete statements."""
        columns = self._table_columns(self._table)
        if not self._is_compatible(columns):
            self._table = self._FALLBACK_TABLE
            self._create_table(self._table)
            columns = self._table_columns(self._table)

        if not columns:
            # If metadata inspection is unavailable, assume the schema created
            # above. This keeps the repository usable on minimal database wrappers.
            columns = {
                "departure_id",
                "station_id",
                "line",
                "planned_departure",
                "delay_seconds",
                "cancelled",
                "observed_at",
            }

        self._columns = columns
        self._has_cancelled = "cancelled" in columns
        self._has_observed_at = "observed_at" in columns
        self._has_destination = "destination" in columns

        primary = self._primary_key_column(self._table)
        if primary in ("departure_id", "sample_id"):
            self._key_column = primary
        elif "departure_id" in columns:
            self._key_column = "departure_id"
        elif "sample_id" in columns:
            self._key_column = "sample_id"
        elif primary:
            self._key_column = primary
        else:
            self._key_column = next(
                (name for name in self._KEY_CANDIDATES if name in columns),
                "departure_id",
            )

        self._build_sql()

    def _is_compatible(self, columns: set[str]) -> bool:
        if not columns:
            return False
        if not all(name in columns for name in self._REQUIRED_COLUMNS):
            return False
        return any(name in columns for name in self._KEY_CANDIDATES)

    def _table_columns(self, table: str) -> set[str]:
        try:
            if self._database.is_postgres:
                rows = self._database.fetch_all(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = ? AND table_schema = current_schema()",
                    (table,),
                )
                return {
                    str(row.get("column_name", "")).lower()
                    for row in rows
                    if row.get("column_name")
                }

            rows = self._database.fetch_all(f"PRAGMA table_info({table})")
            return {
                str(row.get("name", "")).lower()
                for row in rows
                if row.get("name")
            }
        except Exception:
            return set()

    def _primary_key_column(self, table: str) -> str | None:
        try:
            if self._database.is_postgres:
                rows = self._database.fetch_all(
                    "SELECT kcu.column_name AS column_name "
                    "FROM information_schema.table_constraints tc "
                    "JOIN information_schema.key_column_usage kcu "
                    "ON tc.constraint_name = kcu.constraint_name "
                    "AND tc.table_schema = kcu.table_schema "
                    "WHERE tc.table_name = ? "
                    "AND tc.constraint_type = 'PRIMARY KEY' "
                    "AND tc.table_schema = current_schema() "
                    "ORDER BY kcu.ordinal_position",
                    (table,),
                )
                for row in rows:
                    name = str(row.get("column_name", "")).lower()
                    if name:
                        return name
                return None

            rows = self._database.fetch_all(f"PRAGMA table_info({table})")
            for row in rows:
                try:
                    if int(row.get("pk", 0)) > 0:
                        return str(row.get("name", "")).lower()
                except (TypeError, ValueError):
                    continue
            return None
        except Exception:
            return None

    def _build_sql(self) -> None:
        columns = [
            self._key_column,
            "station_id",
            "line",
            "planned_departure",
            "delay_seconds",
        ]
        if self._has_destination:
            columns.append("destination")
        if self._has_observed_at:
            columns.append("observed_at")
        if self._has_cancelled:
            columns.append("cancelled")

        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(
            f"{column} = excluded.{column}"
            for column in columns
            if column != self._key_column
        )
        self._insert_sql = (
            f"INSERT INTO {self._table} ({', '.join(columns)}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT({self._key_column}) DO UPDATE SET {updates}"
        )
        self._delete_sql = (
            f"DELETE FROM {self._table} WHERE {self._key_column} = ?"
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def record_departures(self, departures: list[Departure]) -> None:
        """Upsert one delay observation per departure identity.

        A departure without a real-time delay is removed from the sample store,
        because it cannot contribute to delay statistics. Cancelled departures
        are either removed or stored with cancelled = 1 and filtered out later
        (REQ-005). Keeping exactly one row per identity makes repeated polls
        idempotent (REQ-016).
        """
        observed_at = DepartureNormalizer.to_utc_iso(self._coerce_utc(self._now()))

        for departure in departures:
            sample_key = self._sample_key(departure)

            if departure.delay_seconds is None:
                self._database.execute(self._delete_sql, (sample_key,))
                continue

            if departure.cancelled and not self._has_cancelled:
                self._database.execute(self._delete_sql, (sample_key,))
                continue

            planned_iso = DepartureNormalizer.to_utc_iso(
                self._coerce_utc(departure.planned_departure)
            )
            values = self._insert_values(
                departure=departure,
                sample_key=sample_key,
                planned_iso=planned_iso,
                observed_iso=observed_at,
            )
            self._database.execute(self._insert_sql, values)

    def hourly_stats(
        self,
        station_id: str | None = None,
        hours: int = 24,
    ) -> list[dict[str, Any]]:
        """Return hourly per-line delay averages for the last ``hours`` hours.

        The hour bucket is built in Python so the SQL stays portable between
        SQLite and Postgres. Cancelled departures and departures without a delay
        are excluded (REQ-005, REQ-016).
        """
        if not isinstance(hours, int) or hours <= 0:
            hours = 24

        now = self._coerce_utc(self._now())
        cutoff = now - timedelta(hours=hours)
        cutoff_iso = DepartureNormalizer.to_utc_iso(cutoff)
        now_iso = DepartureNormalizer.to_utc_iso(now)

        conditions = [
            "delay_seconds IS NOT NULL",
            "planned_departure >= ?",
            "planned_departure <= ?",
        ]
        params: list[Any] = [cutoff_iso, now_iso]

        if self._has_cancelled:
            conditions.append("COALESCE(cancelled, 0) = 0")

        if station_id:
            conditions.append("station_id = ?")
            params.append(station_id)

        sql = (
            f"SELECT line, planned_departure, delay_seconds "
            f"FROM {self._table} "
            f"WHERE {' AND '.join(conditions)}"
        )
        rows = self._database.fetch_all(sql, tuple(params))

        buckets: dict[tuple[str, str], list[int]] = {}
        for row in rows:
            try:
                delay = int(row["delay_seconds"])
            except (KeyError, TypeError, ValueError):
                continue

            planned = self._parse_utc(row.get("planned_departure"))
            if planned is None:
                continue

            hour = planned.replace(minute=0, second=0, microsecond=0)
            hour_start = DepartureNormalizer.to_utc_iso(hour)
            line = str(row.get("line") or "")

            key = (line, hour_start)
            bucket = buckets.get(key)
            if bucket is None:
                bucket = [0, 0]
                buckets[key] = bucket
            bucket[0] += delay
            bucket[1] += 1

        result: list[dict[str, Any]] = []
        for (line, hour_start), (total, count) in buckets.items():
            if count <= 0:
                continue
            average = total / count
            if average.is_integer():
                average_value: int | float = int(average)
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
        """Delete delay samples whose planned departure is older than ``cutoff``.

        This implements the 90-day aggregate retention cutoff when called by
        RetentionJob with the configured aggregate cutoff (NFR-009).
        """
        cutoff_iso = DepartureNormalizer.to_utc_iso(self._coerce_utc(cutoff))
        deleted = self._database.execute(
            f"DELETE FROM {self._table} WHERE planned_departure < ?",
            (cutoff_iso,),
        )
        return int(deleted) if deleted and deleted > 0 else 0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _insert_values(
        self,
        departure: Departure,
        sample_key: str,
        planned_iso: str,
        observed_iso: str,
    ) -> tuple[Any, ...]:
        values: list[Any] = [
            sample_key,
            departure.station_id,
            departure.line,
            planned_iso,
            int(departure.delay_seconds),
        ]
        if self._has_destination:
            values.append(departure.destination)
        if self._has_observed_at:
            values.append(observed_iso)
        if self._has_cancelled:
            values.append(1 if departure.cancelled else 0)
        return tuple(values)

    @staticmethod
    def _sample_key(departure: Departure) -> str:
        key = (departure.departure_id or "").strip()
        if key:
            return key
        return departure.identity_key()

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
