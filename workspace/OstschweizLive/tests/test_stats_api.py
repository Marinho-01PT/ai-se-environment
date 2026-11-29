"""Acceptance tests for ``GET /stats/delays`` (REQ-016, REQ-004, REQ-005).

The hourly statistics are derived from the delay samples and the "last 24
hours" window is evaluated against the delay statistics repository's clock.
Every test therefore freezes that clock at ``2030-01-07T09:05:00Z`` through the
documented ``now`` keyword of
:class:`~ostschweiz_live.persistence.delay_stats_repository.DelayStatsRepository`
and :class:`~ostschweiz_live.services.board_service.DepartureBoardService`, and
serves the endpoint with that frozen-clock board service installed through the
public FastAPI dependency ``ostschweiz_live.api.rest.get_board_service``.

The requirement's illustrative hour ``2025-03-04T09:00:00Z`` is exercised at
the equivalent frozen hour ``2030-01-07T09:00:00Z``.  Nothing depends on the
wall clock, on Redis or on the network.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

import pytest

from ostschweiz_live.api.rest import get_board_service
from ostschweiz_live.persistence.delay_stats_repository import DelayStatsRepository
from ostschweiz_live.services.board_service import DepartureBoardService

UTC = timezone.utc

#: Frozen reference instant shared by every statistics test (a Monday, 09:05 UTC).
STATS_NOW = datetime(2030, 1, 7, 9, 5, tzinfo=UTC)

#: The UTC hour bucket that the frozen reference instant falls into.
STATS_HOUR_START = "2030-01-07T09:00:00Z"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _hour_start(moment: datetime) -> str:
    """Return the ISO-8601 'Z' label of the UTC hour that contains ``moment``."""
    bucket = moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return bucket.strftime("%Y-%m-%dT%H:%M:%SZ")


def _database_of(*candidates: Any) -> Any | None:
    """Find the shared ``Database`` object inside the wired core components."""
    for candidate in candidates:
        if candidate is None:
            continue
        for value in getattr(candidate, "__dict__", {}).values():
            if type(value).__name__ == "Database":
                return value
    return None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def stats_clock(fake_clock: Any) -> Any:
    """A frozen clock at :data:`STATS_NOW`, used to pin the 24 hour window."""
    fake_clock.set(STATS_NOW)
    return fake_clock


@pytest.fixture
def stats_repository(core: Any, database_url: str, stats_clock: Any) -> DelayStatsRepository:
    """Delay statistics repository on the app database with a frozen clock."""
    database = _database_of(core, getattr(core, "delay_stats_repository", None))
    if database is None:  # pragma: no cover - defensive fallback
        from ostschweiz_live.persistence.database import Database

        database = Database(database_url)
    return DelayStatsRepository(database, now=stats_clock.now)


@pytest.fixture
def stats_board_service(
    station_config: Any, core: Any, stats_repository: DelayStatsRepository, stats_clock: Any
) -> DepartureBoardService:
    """Board service whose statistics windows run on the frozen clock."""
    return DepartureBoardService(
        station_config,
        core.departure_repository,
        stats_repository,
        now=stats_clock.now,
    )


@pytest.fixture
def stats_client(client: Any, stats_board_service: DepartureBoardService) -> Iterable[Any]:
    """API client whose ``/stats/delays`` route uses the frozen-clock board service."""
    client.app.dependency_overrides[get_board_service] = lambda: stats_board_service
    try:
        yield client
    finally:
        client.app.dependency_overrides.pop(get_board_service, None)


@pytest.fixture
def record_samples(stats_repository: DelayStatsRepository) -> Callable[[Iterable[Any]], list[Any]]:
    """Record one delay sample per departure through the real repository."""

    def _record(departures: Iterable[Any]) -> list[Any]:
        rows = list(departures)
        if rows:
            stats_repository.record_departures(rows)
        return rows

    return _record


# ---------------------------------------------------------------------------
# REQ-016: hourly statistics per line
# ---------------------------------------------------------------------------


def test_hourly_stats_average_three_s1_delays_of_one_hour(
    stats_client: Any, departure_factory: Callable[..., Any], record_samples: Callable[..., Any]
) -> None:
    """REQ-016: three S1 delays of 60/120/300 s yield avg 160 s with 3 samples."""
    base = datetime(2030, 1, 7, 9, 0, tzinfo=UTC)
    record_samples(
        [
            departure_factory(
                line="S1", destination="Wil SG", planned=base + timedelta(minutes=1), delay_seconds=60
            ),
            departure_factory(
                line="S1", destination="Wil SG", planned=base + timedelta(minutes=2), delay_seconds=120
            ),
            departure_factory(
                line="S1", destination="Wil SG", planned=base + timedelta(minutes=3), delay_seconds=300
            ),
        ]
    )

    response = stats_client.get("/stats/delays")

    assert response.status_code == 200
    entries = response.json()
    assert isinstance(entries, list)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["line"] == "S1"
    assert entry["hour_start"] == STATS_HOUR_START
    assert entry["avg_delay_seconds"] == 160
    assert entry["sample_count"] == 3


def test_statistics_are_grouped_per_line_and_hour(
    stats_client: Any,
    stats_clock: Any,
    departure_factory: Callable[..., Any],
    record_samples: Callable[..., Any],
) -> None:
    """REQ-016: departures of two different hours produce two separate entries."""
    eight = datetime(2030, 1, 7, 8, 10, tzinfo=UTC)
    nine = datetime(2030, 1, 7, 9, 1, tzinfo=UTC)
    stats_clock.set(datetime(2030, 1, 7, 8, 15, tzinfo=UTC))
    record_samples([departure_factory(line="S1", planned=eight, delay_seconds=60)])
    stats_clock.set(STATS_NOW)
    record_samples([departure_factory(line="S1", planned=nine, delay_seconds=240)])

    response = stats_client.get("/stats/delays")

    assert response.status_code == 200
    by_hour = {entry["hour_start"]: entry for entry in response.json()}
    assert set(by_hour) == {"2030-01-07T08:00:00Z", "2030-01-07T09:00:00Z"}
    assert by_hour["2030-01-07T08:00:00Z"]["line"] == "S1"
    assert by_hour["2030-01-07T08:00:00Z"]["avg_delay_seconds"] == 60
    assert by_hour["2030-01-07T08:00:00Z"]["sample_count"] == 1
    assert by_hour["2030-01-07T09:00:00Z"]["line"] == "S1"
    assert by_hour["2030-01-07T09:00:00Z"]["avg_delay_seconds"] == 240
    assert by_hour["2030-01-07T09:00:00Z"]["sample_count"] == 1


def test_no_samples_returns_empty_array(stats_client: Any) -> None:
    """REQ-016: without any delay sample the endpoint returns an empty array."""
    response = stats_client.get("/stats/delays")

    assert response.status_code == 200
    assert response.json() == []


def test_departure_older_than_24_hours_does_not_contribute(
    stats_client: Any,
    stats_clock: Any,
    departure_factory: Callable[..., Any],
    record_samples: Callable[..., Any],
) -> None:
    """REQ-016: a departure older than 24 hours contributes to no entry."""
    old = datetime(2030, 1, 4, 9, 10, tzinfo=UTC)
    stats_clock.set(old + timedelta(minutes=5))
    record_samples([departure_factory(line="S1", planned=old, delay_seconds=900)])
    stats_clock.set(STATS_NOW)

    response = stats_client.get("/stats/delays")

    assert response.status_code == 200
    assert response.json() == []


def test_future_departure_does_not_contribute_to_the_statistics(
    stats_client: Any,
    departure_factory: Callable[..., Any],
    record_samples: Callable[..., Any],
) -> None:
    """REQ-016: a departure planned after "now" is outside the last-24-hours window."""
    one_hour_before = STATS_NOW - timedelta(hours=1)
    forty_eight_hours_after = STATS_NOW + timedelta(hours=48)
    record_samples(
        [
            departure_factory(
                station_id="st-gallen", line="S1", planned=one_hour_before, delay_seconds=60
            ),
            departure_factory(
                station_id="st-gallen", line="S1", planned=forty_eight_hours_after, delay_seconds=600
            ),
        ]
    )

    response = stats_client.get("/stats/delays")

    assert response.status_code == 200
    entries = response.json()
    assert len(entries) == 1
    assert entries[0]["line"] == "S1"
    assert entries[0]["hour_start"] == _hour_start(one_hour_before)
    assert entries[0]["avg_delay_seconds"] == 60
    assert entries[0]["sample_count"] == 1


def test_hours_query_parameter_widens_the_window_to_seven_days(
    stats_client: Any,
    stats_clock: Any,
    departure_factory: Callable[..., Any],
    record_samples: Callable[..., Any],
) -> None:
    """REQ-016: the documented ``hours`` filter includes a 3 day old sample at 168 h."""
    old = datetime(2030, 1, 4, 9, 10, tzinfo=UTC)
    stats_clock.set(old + timedelta(minutes=5))
    record_samples([departure_factory(line="S1", planned=old, delay_seconds=900)])
    stats_clock.set(STATS_NOW)

    widened = stats_client.get("/stats/delays", params={"hours": 168})
    assert widened.status_code == 200
    entries = widened.json()
    assert len(entries) == 1
    assert entries[0]["line"] == "S1"
    assert entries[0]["hour_start"] == _hour_start(old)
    assert entries[0]["avg_delay_seconds"] == 900
    assert entries[0]["sample_count"] == 1

    default_window = stats_client.get("/stats/delays", params={"hours": 24})
    assert default_window.status_code == 200
    assert default_window.json() == []


def test_station_query_parameter_filters_the_entries(
    stats_client: Any, departure_factory: Callable[..., Any], record_samples: Callable[..., Any]
) -> None:
    """REQ-016: the documented ``station`` filter only returns that station's lines."""
    base = datetime(2030, 1, 7, 9, 0, tzinfo=UTC)
    record_samples(
        [
            departure_factory(
                station_id="st-gallen", line="S1", planned=base + timedelta(minutes=1), delay_seconds=60
            ),
            departure_factory(
                station_id="wil-sg", line="S5", planned=base + timedelta(minutes=2), delay_seconds=120
            ),
        ]
    )

    response = stats_client.get("/stats/delays", params={"station": "wil-sg"})

    assert response.status_code == 200
    entries = response.json()
    assert [entry["line"] for entry in entries] == ["S5"]
    assert entries[0]["hour_start"] == STATS_HOUR_START
    assert entries[0]["avg_delay_seconds"] == 120
    assert entries[0]["sample_count"] == 1


@pytest.mark.parametrize("hours", [0, 169])
def test_hours_query_parameter_outside_the_documented_range_is_rejected(
    stats_client: Any, hours: int
) -> None:
    """REQ-016: ``hours`` is constrained to the documented range 1..168."""
    response = stats_client.get("/stats/delays", params={"hours": hours})

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# REQ-004: delays that come from a missing prognosis
# ---------------------------------------------------------------------------


def test_null_delay_is_excluded_from_the_average(
    stats_client: Any, departure_factory: Callable[..., Any], record_samples: Callable[..., Any]
) -> None:
    """REQ-004: a null delay is ignored, so a single 300 s sample gives avg 300."""
    base = datetime(2030, 1, 7, 9, 0, tzinfo=UTC)
    without_prognosis = departure_factory(line="S1", planned=base + timedelta(minutes=1))
    assert without_prognosis.delay_seconds is None
    assert without_prognosis.has_real_time is False

    record_samples(
        [
            without_prognosis,
            departure_factory(line="S1", planned=base + timedelta(minutes=2), delay_seconds=300),
        ]
    )

    response = stats_client.get("/stats/delays")

    assert response.status_code == 200
    entries = response.json()
    assert len(entries) == 1
    assert entries[0]["line"] == "S1"
    assert entries[0]["hour_start"] == STATS_HOUR_START
    assert entries[0]["avg_delay_seconds"] == 300
    assert entries[0]["sample_count"] == 1


# ---------------------------------------------------------------------------
# REQ-005: cancelled departures never influence the statistics
# ---------------------------------------------------------------------------


def test_cancelled_departures_are_excluded_from_delay_statistics(
    stats_client: Any, departure_factory: Callable[..., Any], record_samples: Callable[..., Any]
) -> None:
    """REQ-005: four cancelled 600 s departures are ignored; the 60 s one gives the average."""
    base = datetime(2030, 1, 7, 9, 0, tzinfo=UTC)
    samples = [
        departure_factory(
            line="S1",
            planned=base + timedelta(minutes=index),
            delay_seconds=600,
            cancelled=True,
        )
        for index in range(1, 5)
    ]
    samples.append(
        departure_factory(line="S1", planned=base + timedelta(minutes=5), delay_seconds=60)
    )

    record_samples(samples)

    response = stats_client.get("/stats/delays")

    assert response.status_code == 200
    entries = response.json()
    assert len(entries) == 1
    assert entries[0]["line"] == "S1"
    assert entries[0]["hour_start"] == STATS_HOUR_START
    assert entries[0]["avg_delay_seconds"] == 60
    assert entries[0]["sample_count"] == 1
