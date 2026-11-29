"""Database access facade for OstschweizLive.

The system must run on Postgres in docker-compose (REQ-007, REQ-016, NFR-002) and
must stay testable offline, therefore :class:`Database` hides two backends behind a
tiny SQL surface:

* ``postgresql://`` (or ``postgres://``) URLs use a ``psycopg_pool.ConnectionPool``.
* ``sqlite:///`` URLs use a single, lock-protected ``sqlite3`` connection.

All SQL written by the repositories uses ``?`` placeholders; this module rewrites
them to ``%s`` before handing a statement to psycopg.

Timestamp storage
-----------------
Every timestamp column is stored as a fixed-width UTC ISO-8601 text value with a
``Z`` suffix (``2025-03-04T07:15:00Z``), exactly as produced by
``DepartureNormalizer.to_utc_iso`` (REQ-003).  Fixed-width UTC strings sort
chronologically both in SQLite and in Postgres, so boards (``planned_departure >=
?`` ordered ascending) and retention cutoffs work identically on both backends.

Schema highlights
-----------------
``departures`` carries the deduplication identity of REQ-006 as a UNIQUE
constraint over ``(station_id, line, destination, planned_departure)`` plus the
``(station_id, planned_departure)`` index that serves the board query (NFR-002)
and the ``planned_departure`` index used by the retention purge (NFR-009).

``delay_samples`` holds at most one sample per departure identity (the value is
upserted when a later poll reports a new delay) together with the pre-computed
``hour_start`` bucket, which is indexed for the hourly aggregation (REQ-016) and
for the 90 day aggregate retention (NFR-009).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Sequence

logger = logging.getLogger(__name__)

__all__ = ["Database"]

#: Prefixes that select the Postgres backend (the ``+driver`` variants are accepted
#: so that a DSN such as ``postgresql+psycopg://`` keeps working).
POSTGRES_PREFIXES: tuple[str, ...] = (
    "postgresql://",
    "postgres://",
    "postgresql+",
    "postgres+",
)

#: Prefixes that select the SQLite backend.
SQLITE_PREFIXES: tuple[str, ...] = ("sqlite://", "sqlite:")

#: Advisory lock key used to serialise schema creation between the api-service and
#: the ingest-service containers, which both initialise the schema at start-up.
SCHEMA_LOCK_KEY: int = 72_026_001


def _is_postgres_url(url: str) -> bool:
    """Return True when ``url`` selects the Postgres backend."""
    return url.startswith(POSTGRES_PREFIXES)


def _is_sqlite_url(url: str) -> bool:
    """Return True when ``url`` selects the SQLite backend."""
    return url.startswith(SQLITE_PREFIXES)


def _normalise_postgres_url(url: str) -> str:
    """Strip a ``+driver`` suffix from the URL scheme (``postgresql+psycopg`` -> ``postgresql``)."""
    scheme, separator, rest = url.partition("://")
    if not separator:
        return url
    scheme = scheme.split("+", 1)[0]
    return f"{scheme}://{rest}"


def _sqlite_path_from_url(url: str) -> str:
    """Translate a ``sqlite:///`` URL into a filesystem path or ``:memory:``.

    ``sqlite://`` and ``sqlite:///:memory:`` open an in-memory database,
    ``sqlite:///relative.db`` a file relative to the working directory and
    ``sqlite:////absolute/path.db`` an absolute file path.
    """
    if url in ("sqlite:", "sqlite://", "sqlite:///"):
        return ":memory:"
    if url.startswith("sqlite:///"):
        raw = url[len("sqlite:///") :]
    elif url.startswith("sqlite://"):
        raw = url[len("sqlite://") :]
    else:
        raw = url[len("sqlite:") :]
    # Drop query string / fragment such as ``?check_same_thread=false``.
    raw = raw.split("?", 1)[0].split("#", 1)[0]
    if raw in ("", ":memory:", "/:memory:"):
        return ":memory:"
    return raw


def _to_pyformat(sql: str) -> str:
    """Rewrite ``?`` placeholders into psycopg's ``%s`` placeholders.

    Only the SQL produced by the repositories is rewritten: it must not contain
    ``?`` inside a string literal and must not contain a bare ``%`` sign.
    """
    return sql.replace("?", "%s")


def _schema_statements(is_postgres: bool) -> tuple[str, ...]:
    """Return the idempotent DDL statements creating the OstschweizLive schema."""
    boolean = "BOOLEAN" if is_postgres else "INTEGER"
    return (
        f"""
        CREATE TABLE IF NOT EXISTS departures (
            departure_id TEXT PRIMARY KEY,
            station_id TEXT NOT NULL,
            line TEXT NOT NULL,
            destination TEXT NOT NULL,
            planned_departure TEXT NOT NULL,
            expected_departure TEXT,
            delay_seconds INTEGER,
            has_real_time {boolean} NOT NULL,
            cancelled {boolean} NOT NULL,
            last_success_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CONSTRAINT departures_identity_key
                UNIQUE (station_id, line, destination, planned_departure)
        )
        """,
        # Board query: WHERE station_id = ? AND planned_departure >= ? ORDER BY planned_departure (NFR-002).
        """
        CREATE INDEX IF NOT EXISTS idx_departures_station_planned
            ON departures (station_id, planned_departure)
        """,
        # Retention purge: DELETE ... WHERE planned_departure < ? (NFR-009).
        """
        CREATE INDEX IF NOT EXISTS idx_departures_planned
            ON departures (planned_departure)
        """,
        f"""
        CREATE TABLE IF NOT EXISTS delay_samples (
            departure_id TEXT PRIMARY KEY,
            station_id TEXT NOT NULL,
            line TEXT NOT NULL,
            destination TEXT NOT NULL,
            planned_departure TEXT NOT NULL,
            hour_start TEXT NOT NULL,
            delay_seconds INTEGER,
            cancelled {boolean} NOT NULL,
            updated_at TEXT NOT NULL,
            CONSTRAINT delay_samples_identity_key UNIQUE (departure_id)
        )
        """,
        # Hourly aggregation per line for the last 24 hours (REQ-016).
        """
        CREATE INDEX IF NOT EXISTS idx_delay_samples_station_line_hour
            ON delay_samples (station_id, line, hour_start)
        """,
        # Aggregate retention: DELETE ... WHERE hour_start < ? (NFR-009).
        """
        CREATE INDEX IF NOT EXISTS idx_delay_samples_hour
            ON delay_samples (hour_start)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_delay_samples_planned
            ON delay_samples (planned_departure)
        """,
    )


class Database:
    """Thin, thread-safe SQL facade over Postgres or SQLite.

    The class is deliberately unaware of the domain model: repositories build SQL
    with ``?`` placeholders and receive plain dictionaries back.  This keeps the
    read model and the ingest path identical on both backends.
    """

    def __init__(
        self,
        url: str,
        *,
        min_pool_size: int = 1,
        max_pool_size: int = 10,
        connect_timeout_seconds: float = 10.0,
    ) -> None:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("database url must be a non-empty string")
        self.url: str = url
        self.backend: str
        self._min_pool_size = max(1, int(min_pool_size))
        self._max_pool_size = max(self._min_pool_size, int(max_pool_size))
        self._connect_timeout = float(connect_timeout_seconds or 10.0)
        self._ping_timeout = 2.0
        self._lock = threading.RLock()
        self._sqlite_conn: sqlite3.Connection | None = None
        self._sqlite_path: str | None = None
        self._pg_pool: Any | None = None

        if _is_postgres_url(url):
            self.backend = "postgres"
            self._open_postgres()
        elif _is_sqlite_url(url):
            self.backend = "sqlite"
            self._open_sqlite()
        else:
            raise ValueError(
                "unsupported database url; expected postgresql:// or sqlite:/// but got "
                f"{url!r}"
            )
        logger.debug("Database opened for backend %s", self.backend)

    # ------------------------------------------------------------------
    # construction
    # ------------------------------------------------------------------
    @property
    def is_postgres(self) -> bool:
        """Return True when the instance talks to Postgres."""
        return self.backend == "postgres"

    def _open_postgres(self) -> None:
        """Create and start the psycopg connection pool."""
        try:
            from psycopg_pool import ConnectionPool
        except ImportError as exc:  # pragma: no cover - depends on installed extras
            raise RuntimeError(
                "psycopg[pool] is required for postgresql:// database urls"
            ) from exc

        pool = ConnectionPool(
            conninfo=_normalise_postgres_url(self.url),
            min_size=self._min_pool_size,
            max_size=self._max_pool_size,
            timeout=self._connect_timeout,
            kwargs={"connect_timeout": int(max(1, round(self._connect_timeout)))},
            name="ostschweiz-live",
        )
        opener = getattr(pool, "open", None)
        if callable(opener):
            try:
                opener(wait=False)
            except TypeError:  # pragma: no cover - very old psycopg_pool signature
                opener()
        self._pg_pool = pool

    def _open_sqlite(self) -> None:
        """Open the single SQLite connection used by every caller thread."""
        path = _sqlite_path_from_url(self.url)
        if path != ":memory:":
            try:
                Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise RuntimeError(
                    f"cannot create the directory for sqlite database {path!r}: {exc}"
                ) from exc
        connection = sqlite3.connect(
            path,
            check_same_thread=False,
            isolation_level=None,  # autocommit; explicit BEGIN/COMMIT where needed
            timeout=30.0,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        if path != ":memory:":
            try:
                connection.execute("PRAGMA journal_mode = WAL")
            except sqlite3.DatabaseError:  # pragma: no cover - e.g. read-only media
                logger.debug("could not enable WAL journal mode for %s", path)
        self._sqlite_path = path
        self._sqlite_conn = connection

    # ------------------------------------------------------------------
    # schema
    # ------------------------------------------------------------------
    def initialize(self) -> None:
        """Create the schema, deduplication constraint and indexes (REQ-006, NFR-002, NFR-009).

        Safe to call repeatedly and from several containers: Postgres serialises the
        DDL through an advisory transaction lock, SQLite through the instance lock.
        """
        statements = _schema_statements(self.is_postgres)
        if self.is_postgres:
            pool = self._require_pool()
            with pool.connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        _to_pyformat("SELECT pg_advisory_xact_lock(?)"),
                        (SCHEMA_LOCK_KEY,),
                    )
                    for statement in statements:
                        cursor.execute(_to_pyformat(statement))
        else:
            with self._lock:
                connection = self._require_sqlite()
                connection.execute("BEGIN")
                try:
                    for statement in statements:
                        connection.execute(statement)
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
        logger.debug("database schema is ready (%s)", self.backend)

    # ------------------------------------------------------------------
    # query surface
    # ------------------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run a write statement and return the number of affected rows.

        ``sql`` uses ``?`` placeholders; they are translated to ``%s`` on Postgres.
        """
        values = tuple(params)
        if self.is_postgres:
            pool = self._require_pool()
            with pool.connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(_to_pyformat(sql), values)
                    return max(int(cursor.rowcount), 0)
        with self._lock:
            connection = self._require_sqlite()
            cursor = connection.execute(sql, values)
            try:
                return max(int(cursor.rowcount), 0)
            finally:
                cursor.close()

    def execute_many(
        self, sql: str, params_seq: Iterable[Sequence[Any]]
    ) -> int:
        """Run the same write statement for many parameter sets; return affected rows."""
        rows = [tuple(params) for params in params_seq]
        if not rows:
            return 0
        if self.is_postgres:
            pool = self._require_pool()
            with pool.connection() as connection:
                with connection.cursor() as cursor:
                    cursor.executemany(_to_pyformat(sql), rows)
                    return max(int(cursor.rowcount), 0)
        with self._lock:
            connection = self._require_sqlite()
            connection.execute("BEGIN")
            try:
                cursor = connection.executemany(sql, rows)
                try:
                    affected = max(int(cursor.rowcount), 0)
                finally:
                    cursor.close()
                connection.execute("COMMIT")
                return affected
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def fetch_all(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        """Run a read statement and return every row as a dictionary."""
        values = tuple(params)
        if self.is_postgres:
            from psycopg.rows import dict_row

            pool = self._require_pool()
            with pool.connection() as connection:
                with connection.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(_to_pyformat(sql), values)
                    return [dict(row) for row in cursor.fetchall()]
        with self._lock:
            connection = self._require_sqlite()
            cursor = connection.execute(sql, values)
            try:
                return [
                    {key: row[key] for key in row.keys()} for row in cursor.fetchall()
                ]
            finally:
                cursor.close()

    def fetch_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> dict[str, Any] | None:
        """Run a read statement and return the first row as a dictionary, or None."""
        values = tuple(params)
        if self.is_postgres:
            from psycopg.rows import dict_row

            pool = self._require_pool()
            with pool.connection() as connection:
                with connection.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(_to_pyformat(sql), values)
                    row = cursor.fetchone()
                    return dict(row) if row is not None else None
        with self._lock:
            connection = self._require_sqlite()
            cursor = connection.execute(sql, values)
            try:
                row = cursor.fetchone()
                if row is None:
                    return None
                return {key: row[key] for key in row.keys()}
            finally:
                cursor.close()

    # ------------------------------------------------------------------
    # health
    # ------------------------------------------------------------------
    def ping(self) -> bool:
        """Return True when the database answers a trivial query (REQ-033).

        Never raises: an unreachable backend is reported as ``False`` so that
        :class:`~ostschweiz_live.services.health_service.HealthService` can answer
        with a ``degraded`` payload instead of failing the health endpoint.
        """
        try:
            if self.is_postgres:
                pool = self._pg_pool
                if pool is None:
                    return False
                with pool.connection(timeout=self._ping_timeout) as connection:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT 1")
                        cursor.fetchone()
                return True
            with self._lock:
                connection = self._sqlite_conn
                if connection is None:
                    return False
                cursor = connection.execute("SELECT 1")
                try:
                    cursor.fetchone()
                finally:
                    cursor.close()
                return True
        except Exception as exc:  # noqa: BLE001 - health checks must never raise
            logger.warning("database ping failed (%s): %s", self.backend, exc)
            return False

    # ------------------------------------------------------------------
    # lifecycle helpers
    # ------------------------------------------------------------------
    def _require_pool(self) -> Any:
        pool = self._pg_pool
        if pool is None:
            raise RuntimeError("the Postgres connection pool is closed")
        return pool

    def _require_sqlite(self) -> sqlite3.Connection:
        connection = self._sqlite_conn
        if connection is None:
            raise RuntimeError("the SQLite connection is closed")
        return connection

    def close(self) -> None:
        """Close the pool or the SQLite connection; safe to call more than once."""
        with self._lock:
            if self._sqlite_conn is not None:
                try:
                    self._sqlite_conn.close()
                finally:
                    self._sqlite_conn = None
            if self._pg_pool is not None:
                try:
                    self._pg_pool.close()
                finally:
                    self._pg_pool = None
        logger.debug("Database closed (%s)", self.backend)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        target = self._sqlite_path if not self.is_postgres else _normalise_postgres_url(self.url)
        return f"Database(backend={self.backend!r}, target={target!r})"
