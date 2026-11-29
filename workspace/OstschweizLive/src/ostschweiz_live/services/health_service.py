"""Health reporting for the API and the ingest container (REQ-033, NFR-004).

The probe deliberately knows nothing about the query repositories: it only
pings the two shared dependencies (Postgres and Redis) so that ``GET /health``
stays cheap, cannot fail because of a missing table and keeps answering even
while the upstream stationboard API is down (NFR-004).

Both containers wire the very same objects: ``DependencyProbe`` holds the
Postgres pool/database wrapper and the Redis client, ``HealthService`` turns
their answers into the JSON payload used by the ``/health`` endpoint.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

#: Upper bound for a single dependency ping; keeps /health responsive (REQ-033).
PING_TIMEOUT_SECONDS: float = 5.0


def _status_word(ok: bool) -> str:
    """Map a boolean probe result to the ``ok`` / ``down`` status word."""
    return "ok" if ok else "down"


def _is_success(value: Any) -> bool:
    """Interpret a dependency answer (``True``, ``b"PONG"``, a row, ...) as success."""
    if value is None or value is False:
        return False
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value).decode("utf-8", "ignore").strip().upper()
        return text in {"PONG", "OK"} or bool(text)
    if isinstance(value, str):
        text = value.strip().upper()
        return text in {"PONG", "OK"} or bool(text)
    return bool(value)


def _awaitable_to_sync(value: Any, timeout: float = PING_TIMEOUT_SECONDS) -> Any:
    """Resolve ``value`` if it is awaitable, otherwise return it unchanged.

    Dependencies may be sync (psycopg pool, sqlite connection) or async
    (``redis.asyncio`` client). When called from inside a running event loop
    the awaitable is executed on a private loop in a worker thread so that the
    synchronous ``check()`` contract of :class:`HealthService` keeps working.
    """
    if not inspect.isawaitable(value):
        return value

    async def _runner() -> Any:
        return await asyncio.wait_for(value, timeout)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # No loop in this thread: a plain blocking run is safe.
        return asyncio.run(_runner())

    box: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["value"] = asyncio.run(_runner())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller thread
            box["error"] = exc

    thread = threading.Thread(target=_worker, name="dependency-probe", daemon=True)
    thread.start()
    thread.join(timeout + 1.0)
    if thread.is_alive():
        raise TimeoutError("dependency probe ping timed out")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _execute_probe(connection: Any) -> bool:
    """Run ``SELECT 1`` on a synchronous connection/cursor factory target."""
    execute = getattr(connection, "execute", None)
    if not callable(execute):
        return connection is not None
    cursor = _awaitable_to_sync(execute("SELECT 1"))
    fetchone = getattr(cursor, "fetchone", None)
    if not callable(fetchone):
        return cursor is not None
    row = _awaitable_to_sync(fetchone())
    return row is not None


async def _async_execute_probe(connection: Any) -> bool:
    """Run ``SELECT 1`` on an asynchronous connection."""
    if connection is None:
        return False
    execute = getattr(connection, "execute", None)
    if not callable(execute):
        return True
    cursor = execute("SELECT 1")
    if inspect.isawaitable(cursor):
        cursor = await cursor
    fetchone = getattr(cursor, "fetchone", None)
    if not callable(fetchone):
        return cursor is not None
    row = fetchone()
    if inspect.isawaitable(row):
        row = await row
    return row is not None


def _use_connection(factory: Callable[[], Any]) -> bool:
    """Use a pool's ``connection()`` context manager, sync or async."""
    context = factory()
    async_enter = getattr(context, "__aenter__", None)
    if callable(async_enter):

        async def _probe() -> bool:
            async with context as connection:  # type: ignore[union-attr]
                return await _async_execute_probe(connection)

        return _is_success(_awaitable_to_sync(_probe()))

    with context as connection:  # type: ignore[union-attr]
        return _execute_probe(connection)


class DependencyProbe:
    """Thin holder of the Postgres pool and the Redis client (REQ-033).

    The probe never touches the query repositories; it only asks the two
    infrastructure handles whether they are reachable. Any failure - raised
    exception, timeout or falsy answer - is reported as "down" so that a broken
    dependency can never make ``/health`` itself blow up.
    """

    def __init__(self, pg_pool: Any = None, redis_client: Any = None) -> None:
        self.pg_pool: Any = pg_pool
        self.redis_client: Any = redis_client

    # -- Postgres ---------------------------------------------------------
    def ping_postgres(self) -> bool:
        """Return ``True`` when Postgres answers a trivial statement (REQ-033)."""
        target = self.pg_pool
        if target is None:
            return False
        try:
            # Our Database wrapper exposes a dedicated ping() helper.
            ping = getattr(target, "ping", None)
            if callable(ping):
                return _is_success(_awaitable_to_sync(ping()))
            # A live connection (psycopg/sqlite3) can run the statement itself.
            execute = getattr(target, "execute", None)
            if callable(execute):
                return _execute_probe(target)
            # A connection pool hands out connections via connection().
            factory = getattr(target, "connection", None)
            if callable(factory):
                return _use_connection(factory)
            if callable(target):
                return _is_success(_awaitable_to_sync(target()))
            return False
        except Exception:  # noqa: BLE001 - a failed ping simply means "down"
            logger.warning("Postgres dependency probe failed", exc_info=True)
            return False

    # -- Redis ------------------------------------------------------------
    def ping_redis(self) -> bool:
        """Return ``True`` when Redis answers PING (REQ-033)."""
        target = self.redis_client
        if target is None:
            return False
        try:
            ping = getattr(target, "ping", None)
            if callable(ping):
                return _is_success(_awaitable_to_sync(ping()))
            if callable(target):
                return _is_success(_awaitable_to_sync(target()))
            return False
        except Exception:  # noqa: BLE001 - a failed ping simply means "down"
            logger.warning("Redis dependency probe failed", exc_info=True)
            return False


class HealthService:
    """Builds the ``/health`` payload for both containers (REQ-033).

    The reported status is ``ok`` only when both dependencies are reachable;
    otherwise it is ``degraded`` and the routers answer with HTTP 503. All REST
    endpoints of the read model keep serving the last known board regardless of
    this value, which is what NFR-004 requires during an upstream outage.
    """

    def __init__(self, probe: Optional[DependencyProbe] = None) -> None:
        self.probe: DependencyProbe = probe if probe is not None else DependencyProbe()

    def check(self) -> Dict[str, Any]:
        """Probe Postgres and Redis and return the health payload (REQ-033)."""
        postgres_ok = self._probe_dependency("postgres", self.probe.ping_postgres)
        redis_ok = self._probe_dependency("redis", self.probe.ping_redis)
        overall = "ok" if postgres_ok and redis_ok else "degraded"
        if overall != "ok":
            logger.warning(
                "Health check degraded (postgres=%s, redis=%s)",
                _status_word(postgres_ok),
                _status_word(redis_ok),
            )
        return {
            "status": overall,
            "dependencies": {
                "postgres": {
                    "status": _status_word(postgres_ok),
                    "reachable": postgres_ok,
                },
                "redis": {
                    "status": _status_word(redis_ok),
                    "reachable": redis_ok,
                },
            },
            # Flat aliases for simple clients / dashboards.
            "postgres": _status_word(postgres_ok),
            "redis": _status_word(redis_ok),
        }

    @staticmethod
    def _probe_dependency(name: str, ping: Callable[[], bool]) -> bool:
        """Run one probe and never let an exception escape the health endpoint."""
        try:
            return bool(ping())
        except Exception:  # noqa: BLE001 - health must always answer
            logger.warning("Health probe for %s raised", name, exc_info=True)
            return False
