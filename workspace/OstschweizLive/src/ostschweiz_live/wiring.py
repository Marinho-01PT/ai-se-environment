"""Dependency wiring shared by the api-service and the ingest-service containers.

Both containers run the same package but different processes, so the object graph
is built exactly once here and reused by :mod:`ostschweiz_live.app` (read model +
WebSocket fan-out) and :mod:`ostschweiz_live.ingest_app` (poll loop + retention).

Covered requirements:
- REQ-001 / REQ-007 / REQ-008: the ingest components (client, breaker, normalizer,
  repositories, Redis bus, retention job) are wired together.
- REQ-027: the mounted station configuration file is the single source of stations
  for both containers.
- REQ-033 / NFR-004: the health probe is decoupled from the query repositories.
- NFR-009: the retention job runs with configurable cut-offs inside the ingest
  service, so no extra container is needed.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import redis as redis_sync

from ostschweiz_live.domain.models import Station
from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.domain.station_config import StationConfig
from ostschweiz_live.persistence.database import Database
from ostschweiz_live.persistence.delay_stats_repository import DelayStatsRepository
from ostschweiz_live.persistence.departure_repository import DepartureRepository
from ostschweiz_live.services.backoff_circuit_breaker import BackoffCircuitBreaker
from ostschweiz_live.services.board_service import (
    BOARD_LIMIT,
    STALE_AFTER_SECONDS,
    DepartureBoardService,
)
from ostschweiz_live.services.health_service import DependencyProbe, HealthService
from ostschweiz_live.services.ingest_service import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_RETENTION_INTERVAL_SECONDS,
    IngestService,
)
from ostschweiz_live.services.redis_bus import RedisBus
from ostschweiz_live.services.retention_job import (
    DEFAULT_AGGREGATE_RETENTION_DAYS,
    DEFAULT_DEPARTURE_RETENTION_DAYS,
    RetentionJob,
)
from ostschweiz_live.services.stationboard_client import (
    DEFAULT_TIMEOUT_SECONDS,
    StationboardClient,
)
from ostschweiz_live.services.websocket_hub import WebSocketHub

logger = logging.getLogger(__name__)

__all__ = ["CoreComponents", "build_core"]

#: Timeout used by the synchronous dependency probes of ``GET /health`` (REQ-033).
PING_TIMEOUT_SECONDS: float = 5.0

#: Schema creation is retried a few times so a slowly starting Postgres container
#: does not abort the whole stack (REQ-026, NFR-007).
DATABASE_INIT_ATTEMPTS: int = 5
DATABASE_INIT_RETRY_SECONDS: float = 1.0


class _LocalBusProbe:
    """Redis probe used when the in-process bus replaces Redis.

    With an empty ``REDIS_URL`` :class:`RedisBus` fans out inside the process, so
    there is no external Redis dependency that could be unreachable.
    """

    def ping(self) -> bool:
        """The in-process bus is always reachable."""
        return True

    def close(self) -> None:
        """Nothing to release."""
        return None


class _PostgresPoolProbe:
    """Adapter that exposes the psycopg pool (and a ``ping()``) to the health probe.

    :class:`DependencyProbe` only pings dependencies and must not touch the query
    repositories (REQ-033), so it receives the raw pool when the database backend is
    Postgres and a plain ``ping()`` delegate otherwise (``sqlite:///`` fallback).
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        pool: Any = None
        if getattr(database, "is_postgres", False):
            try:
                pool = database._require_pool()
            except Exception:  # pragma: no cover - defensive, pool not ready yet
                logger.debug("psycopg pool is not available for health probing", exc_info=True)
                pool = None
        self._pool = pool

    @property
    def pool(self) -> Any:
        """The underlying psycopg pool, or ``None`` for non-Postgres backends."""
        return self._pool

    def ping(self) -> bool:
        """Answer a simple ``SELECT 1`` through the database facade."""
        return bool(self._database.ping())

    def connection(self, *args: Any, **kwargs: Any) -> Any:
        """Mirror ``psycopg_pool.ConnectionPool.connection`` for the probe."""
        pool = self._pool
        if pool is None:
            raise RuntimeError("no Postgres pool is configured")
        return pool.connection(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        pool = self.__dict__.get("_pool")
        if pool is None:
            raise AttributeError(name)
        return getattr(pool, name)


@dataclass
class CoreComponents:
    """Container with every wired object shared by both containers.

    ``app.py`` uses :attr:`board_service`, :attr:`websocket_hub`, :attr:`redis_bus`
    and :attr:`health_service`; ``ingest_app.py`` uses :attr:`ingest_service`,
    :attr:`station_config` and :attr:`health_service` (REQ-001, REQ-033).
    """

    database: Database
    station_config: StationConfig
    normalizer: DepartureNormalizer
    departure_repository: DepartureRepository
    delay_stats_repository: DelayStatsRepository
    redis_bus: RedisBus
    board_service: DepartureBoardService
    websocket_hub: WebSocketHub
    dependency_probe: DependencyProbe
    health_service: HealthService
    breaker: BackoffCircuitBreaker
    stationboard_client: StationboardClient
    retention_job: RetentionJob
    ingest_service: IngestService
    redis_probe_client: Any = None
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    retention_interval_seconds: float = DEFAULT_RETENTION_INTERVAL_SECONDS

    @property
    def stations(self) -> list[Station]:
        """Return the configured stations (REQ-013, REQ-027)."""
        return self.station_config.list_stations()

    @property
    def client(self) -> StationboardClient:
        """Alias for :attr:`stationboard_client`."""
        return self.stationboard_client

    @property
    def hub(self) -> WebSocketHub:
        """Alias for :attr:`websocket_hub`."""
        return self.websocket_hub

    @property
    def bus(self) -> RedisBus:
        """Alias for :attr:`redis_bus`."""
        return self.redis_bus

    @property
    def probe(self) -> DependencyProbe:
        """Alias for :attr:`dependency_probe`."""
        return self.dependency_probe

    async def aclose(self) -> None:
        """Release every async resource held by the container."""
        try:
            await self.ingest_service.stop()
        except Exception:  # pragma: no cover - shutdown must never raise
            logger.debug("Ingest service shutdown raised", exc_info=True)
        try:
            await self.stationboard_client.aclose()
        except Exception:  # pragma: no cover - defensive
            logger.debug("Stationboard client close raised", exc_info=True)
        try:
            await self.redis_bus.close()
        except Exception:  # pragma: no cover - defensive
            logger.debug("Redis bus close raised", exc_info=True)
        self.close()

    def close(self) -> None:
        """Release the synchronous resources (health probe client, database)."""
        probe_client = self.redis_probe_client
        closer = getattr(probe_client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # pragma: no cover - defensive
                logger.debug("Redis probe close raised", exc_info=True)
        try:
            self.database.close()
        except Exception:  # pragma: no cover - defensive
            logger.warning("Database close raised", exc_info=True)

    def __repr__(self) -> str:
        """Compact representation listing the configured stations."""
        try:
            station_ids = [station.id for station in self.station_config.list_stations()]
        except Exception:  # pragma: no cover - defensive
            station_ids = []
        return f"CoreComponents(stations={station_ids!r})"


def _initialise_database(
    database: Database,
    *,
    attempts: int = DATABASE_INIT_ATTEMPTS,
    retry_seconds: float = DATABASE_INIT_RETRY_SECONDS,
) -> None:
    """Open the pool and create the schema, retrying while the database boots."""
    total_attempts = max(1, attempts)
    last_error: Exception | None = None
    for attempt in range(1, total_attempts + 1):
        try:
            database.initialize()
            return
        except Exception as exc:  # pragma: no cover - depends on the environment
            last_error = exc
            if attempt >= total_attempts:
                break
            logger.warning(
                "Database initialisation failed (attempt %d/%d): %s",
                attempt,
                total_attempts,
                exc,
            )
            time.sleep(retry_seconds)
    if last_error is not None:
        raise last_error
    raise RuntimeError("database initialisation did not run")


def _build_redis_probe(redis_url: str | None) -> Any:
    """Build the synchronous Redis client used by ``GET /health`` (REQ-033).

    A dedicated synchronous client is used because the health probe is a plain
    synchronous function that may run inside the API event loop, where awaiting
    the async client of :class:`RedisBus` is not possible.
    """
    if not redis_url:
        logger.info("REDIS_URL is empty - using the in-process bus for fan-out")
        return _LocalBusProbe()
    try:
        return redis_sync.Redis.from_url(
            redis_url,
            socket_connect_timeout=PING_TIMEOUT_SECONDS,
            socket_timeout=PING_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not build the Redis health probe: %s", exc)
        return None


def _build_stationboard_client(
    base_url: str | None,
    timeout_seconds: float,
) -> StationboardClient:
    """Create the upstream client with the 10 second request timeout (REQ-002)."""
    kwargs: dict[str, Any] = {"timeout_seconds": timeout_seconds}
    if base_url:
        kwargs["base_url"] = base_url
    return StationboardClient(**kwargs)


def build_core(
    database_url: str,
    station_config_path: str | None = None,
    redis_url: str | None = None,
    *,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    retention_interval_seconds: float = DEFAULT_RETENTION_INTERVAL_SECONDS,
    departure_retention_days: int = DEFAULT_DEPARTURE_RETENTION_DAYS,
    aggregate_retention_days: int = DEFAULT_AGGREGATE_RETENTION_DAYS,
    upstream_base_url: str | None = None,
    request_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    board_limit: int = BOARD_LIMIT,
    stale_after_seconds: int = STALE_AFTER_SECONDS,
) -> CoreComponents:
    """Open the database, create the schema and wire every shared component.

    Parameters
    ----------
    database_url:
        ``postgresql://`` URL used by both containers; a ``sqlite:///`` URL is
        accepted for offline development and tests.
    station_config_path:
        Path of the mounted station configuration file. When empty the built-in
        default station list of :class:`StationConfig` is used (REQ-027).
    redis_url:
        Redis Pub/Sub URL; when empty the in-process bus of :class:`RedisBus` is
        used instead (REQ-008).
    """
    if not database_url or not str(database_url).strip():
        raise ValueError("database_url is required to build the core components")

    database = Database(str(database_url))
    _initialise_database(database)

    # Station configuration is the single source of stations for both containers
    # (REQ-013, REQ-027): the ingest service polls exactly the configured list.
    station_config = StationConfig(path=str(station_config_path or ""))
    stations = station_config.load()
    logger.info(
        "Loaded %d configured station(s) from %s",
        len(stations),
        station_config.path or "<built-in defaults>",
    )

    normalizer = DepartureNormalizer()

    # Durable last-known-state store (REQ-007) plus the delay aggregation store.
    departure_repository = DepartureRepository(database)
    delay_stats_repository = DelayStatsRepository(database)

    # Transient fan-out channel (REQ-008): one publisher, one listener per station.
    redis_bus = RedisBus(redis_url=redis_url or None, normalizer=normalizer)

    board_service = DepartureBoardService(
        station_config,
        departure_repository,
        delay_stats_repository,
        normalizer,
        board_limit=board_limit,
        stale_after_seconds=stale_after_seconds,
    )
    websocket_hub = WebSocketHub(board_service, redis_bus)

    # Health probing stays decoupled from the query repositories (REQ-033).
    redis_probe_client = _build_redis_probe(redis_url)
    dependency_probe = DependencyProbe(
        pg_pool=_PostgresPoolProbe(database),
        redis_client=redis_probe_client,
    )
    health_service = HealthService(dependency_probe)

    # Ingest machinery: per-station breaker, upstream client, retention job.
    breaker = BackoffCircuitBreaker()
    stationboard_client = _build_stationboard_client(upstream_base_url, request_timeout_seconds)
    retention_job = RetentionJob(
        departure_repository,
        delay_stats_repository,
        departure_retention_days=departure_retention_days,
        aggregate_retention_days=aggregate_retention_days,
    )
    ingest_service = IngestService(
        station_config,
        stationboard_client,
        normalizer,
        breaker,
        departure_repository,
        delay_stats_repository,
        redis_bus,
        retention_job,
        poll_interval_seconds=poll_interval_seconds,
        retention_interval_seconds=retention_interval_seconds,
    )

    return CoreComponents(
        database=database,
        station_config=station_config,
        normalizer=normalizer,
        departure_repository=departure_repository,
        delay_stats_repository=delay_stats_repository,
        redis_bus=redis_bus,
        board_service=board_service,
        websocket_hub=websocket_hub,
        dependency_probe=dependency_probe,
        health_service=health_service,
        breaker=breaker,
        stationboard_client=stationboard_client,
        retention_job=retention_job,
        ingest_service=ingest_service,
        redis_probe_client=redis_probe_client,
        poll_interval_seconds=float(poll_interval_seconds),
        retention_interval_seconds=float(retention_interval_seconds),
    )
