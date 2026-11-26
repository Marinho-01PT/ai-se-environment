"""Retention job that keeps the Postgres data volume bounded (NFR-009).

The job deletes individual departure rows older than the configurable departure
retention (default 7 days) and hourly delay aggregates older than the
configurable aggregate retention (default 90 days).  It is scheduled by
``IngestService`` as an asyncio task, so it never blocks the poll loop: the
blocking repository calls are dispatched to a worker thread through
``run_async``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from ostschweiz_live.persistence.delay_stats_repository import DelayStatsRepository
from ostschweiz_live.persistence.departure_repository import DepartureRepository

logger = logging.getLogger(__name__)

__all__ = ["RetentionJob"]

DEFAULT_DEPARTURE_RETENTION_DAYS = 7
DEFAULT_AGGREGATE_RETENTION_DAYS = 90


class RetentionJob:
    """Purge expired departures and expired delay aggregates (NFR-009).

    The two retention windows are independent and configurable so that the
    verbose per-departure history is kept short (7 days) while the much smaller
    hourly aggregates survive far longer (90 days) and keep the data volume
    below 1 GB after 30 days of continuous operation.
    """

    def __init__(
        self,
        departure_repository: DepartureRepository,
        delay_stats_repository: DelayStatsRepository,
        *,
        departure_retention_days: int = DEFAULT_DEPARTURE_RETENTION_DAYS,
        aggregate_retention_days: int = DEFAULT_AGGREGATE_RETENTION_DAYS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        """Store the repositories and the retention windows.

        ``now`` is injectable so that tests can pin the cutoffs; it must return
        a timezone-aware datetime (naive values are interpreted as UTC).
        """
        if departure_retention_days < 1:
            raise ValueError("departure_retention_days must be at least 1")
        if aggregate_retention_days < 1:
            raise ValueError("aggregate_retention_days must be at least 1")

        self.departure_repository = departure_repository
        self.delay_stats_repository = delay_stats_repository
        self.departure_retention_days = int(departure_retention_days)
        self.aggregate_retention_days = int(aggregate_retention_days)
        self._now = now or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    def run(self) -> None:
        """Execute one retention pass: departures first, then aggregates (NFR-009).

        Failures are logged and swallowed so that a transient database problem
        never kills the long-running ingest process; the next scheduled pass
        simply retries.
        """
        purged_departures = self.purge_departures()
        purged_aggregates = self.purge_aggregates()
        logger.info(
            "Retention pass finished: purged %d departure rows older than %d days "
            "and %d delay samples older than %d days",
            purged_departures,
            self.departure_retention_days,
            purged_aggregates,
            self.aggregate_retention_days,
        )

    async def run_async(self) -> None:
        """Run :meth:`run` in a worker thread so the event loop stays responsive."""
        await asyncio.to_thread(self.run)

    def purge_departures(self) -> int:
        """Delete departure rows whose planned departure is before the cutoff (NFR-009)."""
        cutoff = self.departure_cutoff()
        try:
            purged = int(self.departure_repository.purge_before(cutoff))
        except Exception:  # pragma: no cover - defensive, logged and retried later
            logger.exception(
                "Purging departures before %s failed", cutoff.isoformat()
            )
            return 0
        if purged:
            logger.info(
                "Purged %d departure rows older than %s (retention %d days)",
                purged,
                cutoff.isoformat(),
                self.departure_retention_days,
            )
        else:
            logger.debug("No departure rows older than %s to purge", cutoff.isoformat())
        return purged

    def purge_aggregates(self) -> int:
        """Delete delay samples whose observation time is before the cutoff (NFR-009)."""
        cutoff = self.aggregate_cutoff()
        try:
            purged = int(self.delay_stats_repository.purge_before(cutoff))
        except Exception:  # pragma: no cover - defensive, logged and retried later
            logger.exception(
                "Purging delay samples before %s failed", cutoff.isoformat()
            )
            return 0
        if purged:
            logger.info(
                "Purged %d delay samples older than %s (retention %d days)",
                purged,
                cutoff.isoformat(),
                self.aggregate_retention_days,
            )
        else:
            logger.debug("No delay samples older than %s to purge", cutoff.isoformat())
        return purged

    def departure_cutoff(self) -> datetime:
        """Return the UTC cutoff used for individual departure rows (NFR-009)."""
        return self._current_time() - timedelta(days=self.departure_retention_days)

    def aggregate_cutoff(self) -> datetime:
        """Return the UTC cutoff used for hourly delay aggregates (NFR-009)."""
        return self._current_time() - timedelta(days=self.aggregate_retention_days)

    # ------------------------------------------------------------------
    # private helpers
    # ------------------------------------------------------------------
    def _current_time(self) -> datetime:
        """Return the current time as an aware UTC datetime."""
        value = self._now()
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"RetentionJob(departure_retention_days={self.departure_retention_days}, "
            f"aggregate_retention_days={self.aggregate_retention_days})"
        )
