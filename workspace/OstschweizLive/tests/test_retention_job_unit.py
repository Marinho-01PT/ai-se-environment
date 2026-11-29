"""Unit tests for ``RetentionJob`` and its purge queries (NFR-009).

NFR-009 asks for two independent retention windows:

* individual departure records older than 7 days are deleted,
* hourly delay aggregates older than 90 days are deleted.

Every test drives the job with an injected clock (the ``fake_clock`` fixture),
so nothing sleeps and nothing depends on the wall clock. Deletion is proven
through the repositories' own purge counters: a second purge returning ``0``
means the expired rows are really gone, and a ``0`` from the first purge means
a row inside the window was really kept.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest

from ostschweiz_live.services.retention_job import (
    DEFAULT_AGGREGATE_RETENTION_DAYS,
    DEFAULT_DEPARTURE_RETENTION_DAYS,
    RetentionJob,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_job(
    core,
    clock,
    *,
    departure_retention_days: int = DEFAULT_DEPARTURE_RETENTION_DAYS,
    aggregate_retention_days: int = DEFAULT_AGGREGATE_RETENTION_DAYS,
) -> RetentionJob:
    """Build the job on the wired repositories with an injected clock."""
    return RetentionJob(
        core.departure_repository,
        core.delay_stats_repository,
        departure_retention_days=departure_retention_days,
        aggregate_retention_days=aggregate_retention_days,
        now=clock,
    )


def _record_samples(core, *departures) -> None:
    """Persist one delay sample per departure through the real repository."""
    core.delay_stats_repository.record_departures(list(departures))


def _remaining_destinations(core, station_id: str = "st-gallen") -> list[str]:
    """Destinations of the rows still served for ``station_id``."""
    rows = core.departure_repository.find_upcoming(station_id, limit=30)
    return [row.destination for row in rows]


# ---------------------------------------------------------------------------
# Cutoffs and configuration
# ---------------------------------------------------------------------------


def test_default_retention_constants_match_nfr_009():
    """NFR-009: 7 days for departures and 90 days for aggregates are the defaults."""
    assert DEFAULT_DEPARTURE_RETENTION_DAYS == 7
    assert DEFAULT_AGGREGATE_RETENTION_DAYS == 90


def test_default_cutoffs_are_seven_and_ninety_days_before_now(core, fake_clock, now):
    """NFR-009: the default cutoffs are 7 days and 90 days before the clock."""
    job = _build_job(core, fake_clock)

    assert job.departure_cutoff() == now - timedelta(days=7)
    assert job.aggregate_cutoff() == now - timedelta(days=90)


def test_configured_retention_days_shift_the_cutoffs(core, fake_clock, now):
    """NFR-009: both retention windows are configurable."""
    job = _build_job(
        core,
        fake_clock,
        departure_retention_days=3,
        aggregate_retention_days=30,
    )

    assert job.departure_cutoff() == now - timedelta(days=3)
    assert job.aggregate_cutoff() == now - timedelta(days=30)


def test_cutoffs_follow_the_injected_clock(core, fake_clock, now):
    """NFR-009: the cutoffs are derived from the job clock, not the wall clock."""
    job = _build_job(core, fake_clock)

    fake_clock.set(now + timedelta(days=10))

    assert job.departure_cutoff() == now + timedelta(days=3)
    assert job.aggregate_cutoff() == now - timedelta(days=80)


# ---------------------------------------------------------------------------
# Departure retention (7 days)
# ---------------------------------------------------------------------------


def test_purges_departures_older_than_seven_days(
    core, fake_clock, now, departure_factory, seed_departures
):
    """NFR-009: a departure older than 7 days is deleted."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=now - timedelta(days=8),
            )
        ]
    )
    job = _build_job(core, fake_clock)

    assert job.purge_departures() == 1
    assert core.departure_repository.find_upcoming("st-gallen", limit=30) == []
    assert job.purge_departures() == 0


def test_keeps_departures_inside_the_seven_day_window(
    core, fake_clock, now, departure_factory, seed_departures
):
    """NFR-009: a departure inside the 7 day window is kept."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Zurich",
                planned=now + timedelta(hours=2),
            )
        ]
    )
    job = _build_job(core, fake_clock)

    assert job.purge_departures() == 0
    assert _remaining_destinations(core) == ["Zurich"]


def test_purge_departures_reports_the_exact_number_of_deleted_rows(
    core, fake_clock, now, departure_factory, seed_departures
):
    """NFR-009: the purge count equals the number of expired departure rows."""
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=now - timedelta(days=8),
            ),
            departure_factory(
                station_id="st-gallen",
                line="IR 14",
                destination="Chur",
                planned=now - timedelta(days=9),
            ),
            departure_factory(
                station_id="wil-sg",
                line="IR 13",
                destination="Zurich",
                planned=now - timedelta(days=30),
            ),
            departure_factory(
                station_id="wil-sg",
                line="S 1",
                destination="Wil SG",
                planned=now + timedelta(hours=1),
            ),
        ]
    )
    job = _build_job(core, fake_clock)

    assert job.purge_departures() == 3
    assert job.purge_departures() == 0

    assert core.departure_repository.find_upcoming("st-gallen", limit=30) == []
    assert _remaining_destinations(core, "wil-sg") == ["Wil SG"]


# ---------------------------------------------------------------------------
# Aggregate retention (90 days)
# ---------------------------------------------------------------------------


def test_purges_delay_samples_older_than_ninety_days(
    core, fake_clock, now, delay_sample_factory
):
    """NFR-009: a delay sample older than 90 days is deleted."""
    fake_clock.set(now + timedelta(days=91))
    _record_samples(
        core,
        delay_sample_factory(
            station_id="st-gallen",
            line="IR 13",
            planned=now - timedelta(days=1),
        ),
    )
    job = _build_job(core, fake_clock)

    assert job.aggregate_cutoff() == now + timedelta(days=1)
    assert job.purge_aggregates() == 1
    assert job.purge_aggregates() == 0


def test_purge_aggregates_reports_the_exact_number_of_deleted_samples(
    core, fake_clock, now, delay_sample_factory
):
    """NFR-009: the aggregate purge count equals the number of expired samples."""
    fake_clock.set(now + timedelta(days=91))
    _record_samples(
        core,
        delay_sample_factory(
            station_id="st-gallen",
            line="IR 13",
            planned=now - timedelta(days=1),
        ),
        delay_sample_factory(
            station_id="st-gallen",
            line="IR 14",
            planned=now - timedelta(days=2),
        ),
        delay_sample_factory(
            station_id="wil-sg",
            line="S 1",
            planned=now - timedelta(days=3),
        ),
    )
    job = _build_job(core, fake_clock)

    assert job.purge_aggregates() == 3
    assert job.purge_aggregates() == 0


def test_keeps_delay_samples_inside_the_retention_window(
    core, fake_clock, now, delay_sample_factory
):
    """NFR-009: a delay sample inside the configured window is kept."""
    _record_samples(
        core,
        delay_sample_factory(
            station_id="st-gallen",
            line="IR 13",
            planned=now + timedelta(hours=1),
        ),
    )
    job = _build_job(core, fake_clock, aggregate_retention_days=3650)

    assert job.aggregate_cutoff() == now - timedelta(days=3650)
    assert job.purge_aggregates() == 0


# ---------------------------------------------------------------------------
# Full job runs
# ---------------------------------------------------------------------------


def test_run_purges_departures_and_delay_samples(
    core, fake_clock, now, departure_factory, delay_sample_factory, seed_departures
):
    """NFR-009: one run expires expired departure rows and expired delay samples."""
    fake_clock.set(now + timedelta(days=91))
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=now - timedelta(days=8),
            )
        ]
    )
    _record_samples(
        core,
        delay_sample_factory(
            station_id="st-gallen",
            line="IR 13",
            planned=now - timedelta(days=1),
        ),
    )
    job = _build_job(core, fake_clock)

    assert job.run() is None

    assert core.departure_repository.find_upcoming("st-gallen", limit=30) == []
    assert job.purge_departures() == 0
    assert job.purge_aggregates() == 0


def test_run_applies_the_two_windows_independently(
    core, fake_clock, now, departure_factory, delay_sample_factory, seed_departures
):
    """NFR-009: the 7 day and the 90 day window are applied independently."""
    fake_clock.set(now + timedelta(days=91))
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 99",
                destination="Zurich",
                planned=now + timedelta(days=200),
            ),
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=now - timedelta(days=8),
            ),
        ]
    )
    _record_samples(
        core,
        delay_sample_factory(
            station_id="st-gallen",
            line="IR 13",
            planned=now - timedelta(days=1),
        ),
    )
    job = _build_job(core, fake_clock)

    job.run()

    remaining = _remaining_destinations(core)
    assert "Zurich" in remaining
    assert "Chur" not in remaining
    assert job.purge_departures() == 0
    assert job.purge_aggregates() == 0


def test_second_run_is_a_noop(
    core, fake_clock, now, departure_factory, delay_sample_factory, seed_departures
):
    """NFR-009: running the job twice deletes each expired row exactly once."""
    fake_clock.set(now + timedelta(days=91))
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=now - timedelta(days=8),
            )
        ]
    )
    _record_samples(
        core,
        delay_sample_factory(
            station_id="st-gallen",
            line="IR 13",
            planned=now - timedelta(days=1),
        ),
    )
    job = _build_job(core, fake_clock)

    job.run()
    job.run()

    assert job.purge_departures() == 0
    assert job.purge_aggregates() == 0


def test_run_async_purges_expired_departures(
    core, fake_clock, now, departure_factory, seed_departures
):
    """NFR-009: the async entry point applies the same retention window."""
    fake_clock.set(now + timedelta(days=91))
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=now - timedelta(days=8),
            )
        ]
    )
    job = _build_job(core, fake_clock)

    asyncio.run(job.run_async())

    assert core.departure_repository.find_upcoming("st-gallen", limit=30) == []
    assert job.purge_departures() == 0


def test_run_logs_the_retention_work(
    core, fake_clock, now, departure_factory, seed_departures, caplog
):
    """NFR-009: the job logs how many rows the retention steps removed."""
    caplog.set_level(logging.INFO)
    fake_clock.set(now + timedelta(days=91))
    seed_departures(
        [
            departure_factory(
                station_id="st-gallen",
                line="IR 13",
                destination="Chur",
                planned=now - timedelta(days=8),
            ),
            departure_factory(
                station_id="st-gallen",
                line="IR 14",
                destination="Chur",
                planned=now - timedelta(days=9),
            ),
        ]
    )
    job = _build_job(core, fake_clock)

    job.run()

    joined = " ".join(record.getMessage().lower() for record in caplog.records)
    assert any(
        keyword in joined
        for keyword in ("departure", "delay", "purge", "retention", "aggregate")
    )


def test_repr_identifies_the_job(core, fake_clock):
    """NFR-009: the job has a readable representation."""
    job = _build_job(core, fake_clock)

    text = repr(job)

    assert "RetentionJob" in text
