"""Ingest orchestration for OstschweizLive.

The :class:`IngestService` runs one asyncio task per configured station, polls the
external stationboard API every 30 seconds (REQ-001), isolates station failures
from each other (REQ-011), applies exponential backoff with jitter (REQ-009) and
a per-station circuit breaker (REQ-010), persists the normalized board in
Postgres (REQ-007), records delay samples (REQ-016), publishes only genuinely
changed departures to Redis (REQ-008) and schedules the retention job (NFR-009).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from ostschweiz_live.domain.models import Departure, Station
from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.domain.station_config import StationConfig
from ostschweiz_live.persistence.delay_stats_repository import DelayStatsRepository
from ostschweiz_live.persistence.departure_repository import DepartureRepository
from ostschweiz_live.services.backoff_circuit_breaker import BackoffCircuitBreaker
from ostschweiz_live.services.redis_bus import RedisBus
from ostschweiz_live.services.retention_job import RetentionJob
from ostschweiz_live.services.stationboard_client import (
    StationboardClient,
    StationboardUnavailable,
)

logger = logging.getLogger(__name__)

__all__ = ["IngestService"]

DEFAULT_POLL_INTERVAL_SECONDS: int = 30
DEFAULT_RETENTION_INTERVAL_SECONDS: int = 3600
#: How often a loop re-checks the breaker while a circuit is open. Keeping this
#: small means the single probe request is sent right when the open window ends
#: (REQ-010) without busy waiting.
BREAKER_POLL_SECONDS: float = 0.5


class IngestService:
    """Poll every configured station, persist, aggregate and publish (REQ-001)."""

    def __init__(
        self,
        station_config: StationConfig,
        client: StationboardClient,
        normalizer: DepartureNormalizer,
        breaker: BackoffCircuitBreaker,
        departure_repository: DepartureRepository,
        delay_stats_repository: DelayStatsRepository,
        redis_bus: RedisBus | None = None,
        retention_job: RetentionJob | None = None,
        *,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        retention_interval_seconds: float = DEFAULT_RETENTION_INTERVAL_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.station_config = station_config
        self.client = client
        self.normalizer = normalizer
        self.breaker = breaker
        self.departure_repository = departure_repository
        self.delay_stats_repository = delay_stats_repository
        self.redis_bus = redis_bus
        self.retention_job = retention_job
        self.poll_interval_seconds = poll_interval_seconds
        self.retention_interval_seconds = retention_interval_seconds
        self._clock: Callable[[], datetime] = now or (
            lambda: datetime.now(timezone.utc)
        )
        self._stop_event: asyncio.Event | None = None
        self._station_tasks: list[asyncio.Task[None]] = []
        self._retention_task: asyncio.Task[None] | None = None
        self._running = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def run(self) -> None:
        """Run one polling task per station plus the retention scheduler.

        The coroutine never returns on its own while at least one station is
        configured; it is expected to be cancelled by the application lifespan
        (REQ-001, NFR-009).
        """
        if self._running:
            logger.warning("IngestService.run() called while already running")
            return

        self._running = True
        self._stop_event = asyncio.Event()
        station_tasks: list[asyncio.Task[None]] = []
        try:
            stations = self.station_config.list_stations()
            logger.info(
                "Starting ingest for %d station(s) with a %ss poll interval",
                len(stations),
                self.poll_interval_seconds,
            )
            for station in stations:
                station_tasks.append(
                    asyncio.create_task(
                        self._station_loop(station),
                        name=f"ingest-poll-{station.id}",
                    )
                )
            self._station_tasks = station_tasks

            wait_for: list[asyncio.Task[None]] = list(station_tasks)
            retention_task = self.schedule_retention()
            if retention_task is not None:
                wait_for.append(retention_task)

            if wait_for:
                await asyncio.gather(*wait_for)
            else:
                event = self._stop_event
                if event is not None:
                    await event.wait()
        finally:
            await self._shutdown()

    async def stop(self) -> None:
        """Signal every loop to stop and wait for the tasks to finish."""
        await self._shutdown()

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------
    async def poll_station(self, station_id: str) -> bool:
        """Perform one full poll cycle for a single station.

        Fetches the upstream stationboard, normalizes it, upserts the departures
        idempotently (REQ-006, REQ-007), records delay samples (REQ-016) and
        publishes only the rows that actually changed (REQ-008).

        The upstream outcome is recorded with the circuit breaker exactly once
        per poll (REQ-002, REQ-009, REQ-010): a failed or timed-out request is a
        breaker failure, a successful request resets the failure counter.

        Returns:
            ``True`` when the stationboard was fetched and processed,
            ``False`` when the upstream request failed.
        """
        station = self.station_config.get_station(station_id)

        try:
            entries = await self.client.fetch_stationboard(station.upstream_id)
        except StationboardUnavailable as exc:
            # A timeout or transport error counts as a failed attempt (REQ-002).
            self.breaker.record_failure(station_id)
            logger.warning(
                "Stationboard request for station %s failed (%s)",
                station_id,
                exc,
            )
            return False

        # The upstream answered: the breaker resets its failure counter and a
        # half-open probe is closed again (REQ-010).
        self.breaker.record_success(station_id)

        if isinstance(entries, dict):
            raw: dict[str, Any] = entries
        else:
            raw = {"stationboard": list(entries or [])}

        departures = self.normalizer.normalize(raw, station) or []
        poll_time = self._current_time()
        self._stamp_last_success(departures, poll_time)

        changed: list[Departure] = []
        if departures:
            # Persist first so the read model never observes a published update
            # that is not yet queryable (REQ-007, REQ-012).
            changed = self.departure_repository.upsert_departures(departures) or []
            self._record_delay_samples(departures)

        logger.debug(
            "Poll for station %s produced %d departure(s), %d changed",
            station_id,
            len(departures),
            len(changed),
        )
        await self._publish_changes(station_id, changed)
        return True

    async def _station_loop(self, station: Station) -> None:
        """Independent poll loop for one station (REQ-011).

        The loop is the only place that consumes the circuit breaker, which is
        what guarantees that exactly one probe request is sent after an open
        window (REQ-010). Successes and failures are counted inside
        :meth:`poll_station` so they are recorded exactly once per attempt.
        """
        station_id = station.id
        failures = 0
        loop = asyncio.get_running_loop()
        logger.info(
            "Polling station %s (upstream %s) every %ss",
            station_id,
            station.upstream_id,
            self.poll_interval_seconds,
        )

        while not self._is_stopping():
            started_at = loop.time()

            if not self.breaker.allow_request(station_id):
                # Circuit open or a half-open probe is still in flight: wait a
                # short moment and let allow_request() decide again (REQ-010).
                await self._sleep(BREAKER_POLL_SECONDS)
                continue

            try:
                succeeded = await self.poll_station(station_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Unexpected error while polling station %s", station_id
                )
                # The upstream call already succeeded (or was never reached), so
                # release a half-open probe instead of leaving it in flight
                # forever.
                self._release_probe(station_id)
                await self._sleep(float(self.poll_interval_seconds))
                continue

            if succeeded is False:
                delay = self._failure_delay(station_id, failures + 1)
                failures += 1
                logger.warning(
                    "Poll for station %s failed (%d consecutive failure(s)); "
                    "retrying in %.1fs",
                    station_id,
                    failures,
                    delay,
                )
                await self._sleep(delay)
                continue

            failures = 0
            elapsed = loop.time() - started_at
            await self._sleep(
                max(0.0, float(self.poll_interval_seconds) - elapsed)
            )

        logger.info("Stopped ingest loop for station %s", station_id)

    # ------------------------------------------------------------------
    # Retention scheduling (NFR-009)
    # ------------------------------------------------------------------
    def schedule_retention(self) -> asyncio.Task[None] | None:
        """Schedule the periodic retention purge inside the running loop."""
        if self.retention_job is None:
            return None
        if self._retention_task is not None and not self._retention_task.done():
            return self._retention_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("schedule_retention() requires a running event loop")
            return None
        self._retention_task = loop.create_task(
            self._retention_loop(), name="ingest-retention"
        )
        return self._retention_task

    async def _retention_loop(self) -> None:
        interval = max(1.0, float(self.retention_interval_seconds))
        while not self._is_stopping():
            try:
                await self._run_retention_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - defensive, job logs itself
                logger.exception("Retention job failed")
            await self._sleep(interval)

    async def _run_retention_once(self) -> None:
        job = self.retention_job
        if job is None:
            return
        run_async = getattr(job, "run_async", None)
        if callable(run_async):
            await run_async()
            return
        await asyncio.to_thread(job.run)

    # ------------------------------------------------------------------
    # Publishing (REQ-008)
    # ------------------------------------------------------------------
    async def _publish_changes(
        self, station_id: str, departures: list[Departure]
    ) -> None:
        """Publish each changed departure on ``station:{station_id}``."""
        bus = self.redis_bus
        if bus is None or not departures:
            return

        payloads = [
            self._build_update_payload(departure, station_id)
            for departure in departures
        ]
        try:
            results = await asyncio.gather(
                *(bus.publish_change(station_id, payload) for payload in payloads),
                return_exceptions=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Could not publish departure updates for station %s", station_id
            )
            return

        for result in results:
            if isinstance(result, Exception):
                logger.warning(
                    "Redis publish for station %s failed: %s", station_id, result
                )

    def _build_update_payload(
        self, departure: Departure, station_id: str
    ) -> dict[str, Any]:
        """Build the JSON payload pushed to WebSocket clients (REQ-018).

        The departure fields are present both nested under ``departure`` and at
        the top level, so a client can merge the update without knowing the
        original snapshot shape.
        """
        serialized = self._serialize_departure(departure, station_id)
        payload: dict[str, Any] = {
            "type": "update",
            "station_id": station_id,
            "departure": serialized,
        }
        for key, value in serialized.items():
            payload.setdefault(key, value)
        return payload

    def _serialize_departure(
        self, departure: Departure, station_id: str
    ) -> dict[str, Any]:
        to_iso = self.normalizer.to_utc_iso
        expected = departure.expected_departure
        last_success = departure.last_success_at
        return {
            "departure_id": departure.departure_id,
            "station_id": departure.station_id or station_id,
            "line": departure.line,
            "destination": departure.destination,
            "planned_departure": to_iso(departure.planned_departure),
            "expected_departure": to_iso(expected) if expected is not None else None,
            "delay_seconds": departure.delay_seconds,
            "has_real_time": departure.has_real_time,
            "cancelled": departure.cancelled,
            "last_success_at": to_iso(last_success) if last_success is not None else None,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _record_delay_samples(self, departures: list[Departure]) -> None:
        repository = self.delay_stats_repository
        if repository is None:
            return
        try:
            repository.record_departures(departures)
        except Exception:  # pragma: no cover - statistics are best effort
            logger.exception("Could not record delay samples")

    def _stamp_last_success(
        self, departures: list[Departure], poll_time: datetime
    ) -> None:
        """Ensure every departure carries the successful poll time (REQ-012)."""
        for departure in departures:
            if departure.last_success_at is not None:
                continue
            try:
                departure.last_success_at = poll_time
            except Exception:  # pragma: no cover - immutable object safety
                logger.debug(
                    "Departure %s is immutable; keeping its last_success_at",
                    departure.departure_id,
                )

    def _failure_delay(self, station_id: str, attempt: int) -> float:
        """Backoff for the next retry, or a short wait while the circuit is open.

        Args:
            station_id: station whose retry delay is requested.
            attempt: 1-based number of the failed attempt (REQ-009).
        """
        if self._breaker_is_open(station_id):
            # The circuit just opened; the loop must wait out the open window
            # and then send exactly one probe (REQ-010).
            return BREAKER_POLL_SECONDS
        try:
            return max(0.0, float(self.breaker.next_delay(attempt)))
        except Exception:  # pragma: no cover - defensive fallback
            capped = min(60.0, 1.0 * (2 ** min(max(attempt - 1, 0), 6)))
            return capped

    def _breaker_state(self, station_id: str) -> str:
        states = getattr(self.breaker, "state", None)
        if isinstance(states, dict):
            return str(states.get(station_id, "closed")).strip().lower()
        return "closed"

    def _breaker_is_open(self, station_id: str) -> bool:
        state = self._breaker_state(station_id)
        return "open" in state and "half" not in state

    def _release_probe(self, station_id: str) -> None:
        """Release a half-open probe that never reached the upstream API."""
        if "half" not in self._breaker_state(station_id):
            return
        try:
            self.breaker.record_failure(station_id)
        except Exception:  # pragma: no cover - defensive
            logger.debug(
                "Could not release half-open probe for station %s",
                station_id,
                exc_info=True,
            )

    def _current_time(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _is_stopping(self) -> bool:
        event = self._stop_event
        return event is not None and event.is_set()

    async def _sleep(self, seconds: float) -> None:
        """Sleep, waking up immediately when the service is stopping."""
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        event = self._stop_event
        if event is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _shutdown(self) -> None:
        event = self._stop_event
        if event is not None:
            event.set()

        tasks: list[asyncio.Task[None]] = list(self._station_tasks)
        retention = self._retention_task
        if retention is not None and retention not in tasks:
            tasks.append(retention)
        self._station_tasks = []
        self._retention_task = None

        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                try:
                    await task
                except Exception:  # pragma: no cover - already logged by the loop
                    logger.debug("Ingest task ended with an error", exc_info=True)

        self._running = False
        self._stop_event = None
