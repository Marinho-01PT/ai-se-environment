"""SQLite persistence gateway for calendar events and recurrence exceptions.

This module is the only place in the application that talks to SQLite.  It
implements the storage contract required by REQ-013, REQ-015, REQ-017,
NFR-002, NFR-003 and NFR-006:

* events and their weekly recurrence metadata are stored in a local SQLite
  file created on first use,
* range queries return plain events overlapping the requested range plus all
  weekly series that can have an occurrence inside the range,
* exceptions for single-occurrence edits and cancellations are stored in a
  second table and can be fetched for many event ids in one query,
* deleting a series removes its exception rows through ``ON DELETE CASCADE``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterator

from calendar_app.domain.event import Event
from calendar_app.domain.event_exception import EventException


class EventRepository:
    """Persistence gateway for :class:`Event` and :class:`EventException`.

    The repository opens a short-lived SQLite connection for every operation
    when a file database is used.  For the special path ``":memory:"`` a
    single connection is kept alive so that the in-memory schema survives
    between calls.
    """

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._memory_connection: sqlite3.Connection | None = None

        if self.db_path == ":memory:":
            # ``check_same_thread=False`` lets the Flask test client use the
            # same in-memory database from its request thread.  The production
            # application uses a file database instead.
            self._memory_connection = sqlite3.connect(
                ":memory:", check_same_thread=False
            )
            self._memory_connection.row_factory = sqlite3.Row
            self._memory_connection.execute("PRAGMA foreign_keys = ON")
        else:
            db_file = Path(self.db_path).expanduser()
            db_file.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(db_file)

        self.init_schema()

    # ------------------------------------------------------------------
    # Connection handling
    # ------------------------------------------------------------------
    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection and commit or roll back the work."""
        if self._memory_connection is not None:
            conn = self._memory_connection
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------
    def init_schema(self) -> None:
        """Create the tables and indexes if they do not exist yet (REQ-015)."""
        schema = """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            start TEXT NOT NULL,
            end TEXT NOT NULL,
            all_day INTEGER NOT NULL DEFAULT 0,
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            recurrence_frequency TEXT,
            recurrence_weekday INTEGER,
            recurrence_until TEXT,
            recurrence_count INTEGER
        );

        CREATE TABLE IF NOT EXISTS event_exceptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            occurrence_date TEXT NOT NULL,
            cancelled INTEGER NOT NULL DEFAULT 0,
            override_data TEXT,
            UNIQUE (event_id, occurrence_date),
            FOREIGN KEY (event_id) REFERENCES events (id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_events_start ON events (start);
        CREATE INDEX IF NOT EXISTS idx_events_recurrence ON events (recurrence_frequency);
        CREATE INDEX IF NOT EXISTS idx_event_exceptions_event_id ON event_exceptions (event_id);
        """
        with self._connection() as conn:
            conn.executescript(schema)

    # ------------------------------------------------------------------
    # Event CRUD
    # ------------------------------------------------------------------
    def save(self, event: Event) -> Event:
        """Insert a new event and assign its generated id (REQ-001, REQ-015)."""
        if event.created_at is None:
            event.created_at = datetime.now()

        values = self._event_values(event)
        with self._connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO events (
                    title, start, end, all_day, description, created_at,
                    recurrence_frequency, recurrence_weekday,
                    recurrence_until, recurrence_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
            event.id = int(cursor.lastrowid)
        return event

    def update(self, event: Event) -> Event:
        """Persist the changed fields of an existing event (REQ-004)."""
        if event.id is None:
            raise ValueError("Cannot update an event without an id")

        values = self._event_values(event)
        with self._connection() as conn:
            conn.execute(
                """
                UPDATE events SET
                    title = ?,
                    start = ?,
                    end = ?,
                    all_day = ?,
                    description = ?,
                    created_at = ?,
                    recurrence_frequency = ?,
                    recurrence_weekday = ?,
                    recurrence_until = ?,
                    recurrence_count = ?
                WHERE id = ?
                """,
                values + (event.id,),
            )
        return event

    def delete(self, event_id: int) -> None:
        """Delete an event and, through the cascade, its exceptions (REQ-005)."""
        with self._connection() as conn:
            conn.execute("DELETE FROM events WHERE id = ?", (event_id,))

    def find_by_id(self, event_id: int) -> Event | None:
        """Return one event or ``None`` when the id does not exist."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM events WHERE id = ?", (event_id,)
            ).fetchone()
        return self._row_to_event(row) if row is not None else None

    def find_in_range(self, range_start: date, range_end: date) -> list[Event]:
        """Return events relevant for an inclusive date range.

        The result contains

        * plain events whose time span overlaps the requested range,
        * zero-length all-day events whose date falls inside the range
          (all-day events carry no meaningful time span, so they must not be
          dropped by a strict half-open overlap predicate),
        * every weekly series whose first occurrence starts on or before the
          last day of the range and whose last possible occurrence (bounded by
          ``until_date`` or ``count``) is not before the range starts.

        The returned series are expanded into actual occurrences by
        :class:`~calendar_app.services.recurrence_service.RecurrenceService`
        (REQ-006, REQ-007, REQ-011).
        """
        start_date = self._as_date(range_start)
        end_date = self._as_date(range_end)
        if start_date is None or end_date is None:
            return []
        if end_date < start_date:
            start_date, end_date = end_date, start_date

        range_start_date = start_date.isoformat()
        range_end_date = end_date.isoformat()
        range_start_iso = datetime.combine(
            start_date, time.min
        ).isoformat(timespec="seconds")
        range_end_exclusive = datetime.combine(
            end_date + timedelta(days=1), time.min
        ).isoformat(timespec="seconds")

        # Plain events: a normal half-open overlap on the stored time span,
        # plus an explicit branch that keeps all-day rows whose start and end
        # collapse to the same instant (REQ-009 keeps all-day events free of
        # a time, so their stored span may be zero-length).
        #
        # Recurring series: only ``start`` must be on or before the last day of
        # the range; occurrences after the series start are produced by the
        # recurrence expansion, therefore a series that begins before the
        # requested range must not be filtered out here (REQ-010, REQ-011).
        query = """
            SELECT *
            FROM events
            WHERE
                (
                    recurrence_frequency IS NULL
                    AND start < :range_end_exclusive
                    AND (
                        end > :range_start_iso
                        OR (
                            all_day = 1
                            AND julianday(end) <= julianday(start)
                            AND date(start) >= :range_start_date
                            AND date(start) <= :range_end_date
                        )
                    )
                )
                OR
                (
                    recurrence_frequency IS NOT NULL
                    AND start < :range_end_exclusive
                    AND (
                        recurrence_until IS NULL
                        OR date(recurrence_until) >= :range_start_date
                    )
                    AND (
                        recurrence_count IS NULL
                        OR date(
                            start,
                            '+' || ((recurrence_count - 1) * 7) || ' days'
                        ) >= :range_start_date
                    )
                )
            ORDER BY start ASC, id ASC
        """
        params = {
            "range_end_exclusive": range_end_exclusive,
            "range_start_iso": range_start_iso,
            "range_start_date": range_start_date,
            "range_end_date": range_end_date,
        }
        with self._connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_event(row) for row in rows]

    def search_by_title(self, query: str) -> list[Event]:
        """Return events whose title contains ``query`` case-insensitively.

        Results are ordered by start date-time ascending (REQ-013).  An empty
        query matches every event, which allows the search panel to reset to a
        complete list if desired.
        """
        escaped = (
            query.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        pattern = f"%{escaped.lower()}%"
        sql = (
            "SELECT * FROM events "
            "WHERE LOWER(title) LIKE ? ESCAPE '\\' "
            "ORDER BY start ASC, id ASC"
        )
        with self._connection() as conn:
            rows = conn.execute(sql, (pattern,)).fetchall()
        return [self._row_to_event(row) for row in rows]

    # ------------------------------------------------------------------
    # Recurrence exceptions
    # ------------------------------------------------------------------
    def save_exception(self, exception: EventException) -> None:
        """Insert or replace an exception for a single occurrence (REQ-012)."""
        if exception.event_id is None or exception.occurrence_date is None:
            raise ValueError(
                "Event exception requires event_id and occurrence_date"
            )

        override = (
            json.dumps(exception.override_data, default=self._json_default)
            if exception.override_data
            else None
        )
        occurrence_date = exception.occurrence_date.isoformat()

        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO event_exceptions (
                    event_id, occurrence_date, cancelled, override_data
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT (event_id, occurrence_date) DO UPDATE SET
                    cancelled = excluded.cancelled,
                    override_data = excluded.override_data
                """,
                (
                    exception.event_id,
                    occurrence_date,
                    1 if exception.cancelled else 0,
                    override,
                ),
            )
            row = conn.execute(
                """
                SELECT id FROM event_exceptions
                WHERE event_id = ? AND occurrence_date = ?
                """,
                (exception.event_id, occurrence_date),
            ).fetchone()
            if row is not None:
                exception.id = int(row["id"])

    def find_exceptions_for(
        self, event_ids: list[int]
    ) -> dict[int, list[EventException]]:
        """Fetch all exceptions for several events in one query (REQ-012)."""
        if not event_ids:
            return {}

        placeholders = ", ".join("?" for _ in event_ids)
        query = (
            f"SELECT * FROM event_exceptions "
            f"WHERE event_id IN ({placeholders}) "
            f"ORDER BY event_id ASC, occurrence_date ASC"
        )
        with self._connection() as conn:
            rows = conn.execute(query, tuple(event_ids)).fetchall()

        result: dict[int, list[EventException]] = {}
        for row in rows:
            event_id = int(row["event_id"])
            exception = EventException(
                id=int(row["id"]),
                event_id=event_id,
                occurrence_date=date.fromisoformat(row["occurrence_date"]),
                cancelled=bool(row["cancelled"]),
                override_data=(
                    json.loads(row["override_data"])
                    if row["override_data"]
                    else {}
                ),
            )
            result.setdefault(event_id, []).append(exception)
        return result

    # ------------------------------------------------------------------
    # Serialisation helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _as_date(value: Any) -> date | None:
        """Coerce ``value`` into a plain :class:`datetime.date` if possible."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                return None
        return None

    @staticmethod
    def _format_datetime(value: datetime | str | None) -> str | None:
        """Serialise a datetime as an ISO 8601 local string.

        The value is written verbatim with its full precision (including
        microseconds) so that a stored event can be read back unchanged,
        as required by REQ-015 and NFR-003.  Strings returned by an earlier
        read are passed through untouched.
        """
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.replace(tzinfo=None).isoformat()
        return str(value)

    @staticmethod
    def _json_default(obj: Any) -> Any:
        """Fallback JSON encoder for date/datetime values in overrides."""
        if isinstance(obj, datetime):
            return obj.replace(tzinfo=None).isoformat()
        if isinstance(obj, date):
            return obj.isoformat()
        if hasattr(obj, "to_dict"):
            return obj.to_dict()
        raise TypeError(
            f"Object of type {type(obj).__name__} is not JSON serializable"
        )

    def _event_values(self, event: Event) -> tuple[Any, ...]:
        """Convert an event into the column tuple used by INSERT/UPDATE."""
        recurrence = event.recurrence
        if recurrence is None:
            frequency = weekday = until = count = None
        else:
            frequency = recurrence.frequency
            weekday = recurrence.weekday
            until = (
                recurrence.until_date.isoformat()
                if recurrence.until_date is not None
                else None
            )
            count = recurrence.count

        return (
            event.title,
            self._format_datetime(event.start),
            self._format_datetime(event.end),
            1 if event.all_day else 0,
            event.description or "",
            self._format_datetime(event.created_at),
            frequency,
            weekday,
            until,
            count,
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> Event:
        """Rebuild an :class:`Event` from a database row."""
        recurrence = None
        if row["recurrence_frequency"]:
            recurrence = {
                "frequency": row["recurrence_frequency"],
                "weekday": row["recurrence_weekday"],
                "until_date": row["recurrence_until"],
                "count": row["recurrence_count"],
            }

        return Event(
            {
                "id": row["id"],
                "title": row["title"],
                "start": row["start"],
                "end": row["end"],
                "all_day": bool(row["all_day"]),
                "description": row["description"],
                "created_at": row["created_at"],
                "recurrence": recurrence,
            }
        )
