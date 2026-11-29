"""Acceptance tests for the departure board read model.

Traces to REQ-007, REQ-012, REQ-014, NFR-002 and NFR-004.

Every board is seeded through the real repository on the per-test SQLite
database and read back over the public HTTP surface of ``create_app``; no
upstream call is ever made, so the "upstream is down" scenarios are exactly
what the API container sees during an outage.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import pytest

UTC = timezone.utc

#: The board size promised by REQ-014.
BOARD_LIMIT = 30

#: The acceptance criteria say "gss"; the mounted five-station configuration
#: (REQ-013) gives St. Gallen the id ``st-gallen``.
STATION_ID = "st-gallen"

#: The ids of the five stations in the mounted configuration file.
STATION_IDS: tuple[str, ...] = (
    "st-gallen",
    "wil-sg",
    "rorschach",
    "buchs-sg",
    "heerbrugg",
)

#: Departures before this instant are "past" for every realistic wall clock.
PAST_START = datetime(2020, 1, 1, 8, 0, tzinfo=UTC)

#: Fixed future base instant for the deterministic boards (2030-01-07).
FUTURE_START = datetime(2030, 1, 7, 9, 0, tzinfo=UTC)

#: Fixed timestamp of the last successful poll used by most boards.
FUTURE_LAST_SUCCESS = datetime(2030, 1, 7, 8, 0, tzinfo=UTC)

#: The exact outage scenario of REQ-012 (upstream down since 10:10 that day).
OUTAGE_LAST_SUCCESS = datetime(2025, 3, 4, 10, 0, tzinfo=UTC)

#: The fields REQ-014 promises on every departure item.
DEPARTURE_FIELDS = frozenset(
    {
        "departure_id",
        "line",
        "destination",
        "planned_departure",
        "expected_departure",
        "delay_seconds",
        "has_real_time",
        "cancelled",
        "last_success_at",
        "is_stale",
    }
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def iso_z(moment: datetime) -> str:
    """Serialize ``moment`` the way the API promises to (``...Z``, seconds)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    """Parse an API timestamp into an aware UTC datetime."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def series(
    departure_factory: Callable[..., Any],
    count: int,
    *,
    start: datetime,
    step_minutes: int = 5,
    station_id: str = STATION_ID,
    line: str = "IR 13",
    destination: str = "Chur",
    **overrides: Any,
) -> list[Any]:
    """Build ``count`` distinct departures ``step_minutes`` apart from ``start``."""
    return [
        departure_factory(
            station_id=station_id,
            line=line,
            destination=destination,
            planned=start + timedelta(minutes=step_minutes * index),
            **overrides,
        )
        for index in range(count)
    ]


def get_board(client: Any, station_id: str = STATION_ID) -> dict[str, Any]:
    """GET the departure board and assert the transport level is healthy."""
    response = client.get(f"/stations/{station_id}/departures")
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, dict)
    assert isinstance(body.get("departures"), list)
    return body


# ---------------------------------------------------------------------------
# REQ-014 - the upcoming departure board
# ---------------------------------------------------------------------------


def test_returns_the_thirty_soonest_future_departures(
    client, seed_departures, departure_factory
):
    """REQ-014: 10 past + 35 future rows yield exactly the 30 soonest, ascending."""
    past = series(
        departure_factory,
        10,
        start=PAST_START,
        line="S 1",
        destination="Wil SG",
        last_success_at=FUTURE_LAST_SUCCESS,
    )
    future = series(
        departure_factory,
        35,
        start=FUTURE_START,
        last_success_at=FUTURE_LAST_SUCCESS,
    )
    seed_departures(past + future)

    body = get_board(client)
    items = body["departures"]

    assert len(items) == BOARD_LIMIT
    planned = [parse_iso(item["planned_departure"]) for item in items]
    assert planned == sorted(planned), "board must be sorted ascending"
    assert all(moment > datetime.now(UTC) for moment in planned), (
        "past departures must never appear on the upcoming board"
    )
    assert planned == [departure.planned_departure for departure in future[:BOARD_LIMIT]]


def test_board_item_exposes_the_documented_fields(
    client, seed_departures, departure_factory
):
    """REQ-014: every item carries departure_id, line, destination, times, flags."""
    planned = FUTURE_START
    expected = planned + timedelta(seconds=180)
    departure = departure_factory(
        station_id=STATION_ID,
        line="IC 5",
        destination="Zürich HB",
        planned=planned,
        expected=expected,
        last_success_at=FUTURE_LAST_SUCCESS,
    )
    seed_departures([departure])

    body = get_board(client)
    assert body["last_success_at"] == iso_z(FUTURE_LAST_SUCCESS)

    items = body["departures"]
    assert len(items) == 1
    item = items[0]

    assert DEPARTURE_FIELDS <= set(item)
    assert isinstance(item["departure_id"], str) and item["departure_id"]
    assert item["line"] == "IC 5"
    assert item["destination"] == "Zürich HB"
    assert item["planned_departure"] == iso_z(planned)
    assert item["expected_departure"] == iso_z(expected)
    assert item["delay_seconds"] == 180
    assert item["has_real_time"] is True
    assert item["cancelled"] is False
    assert item["last_success_at"] == iso_z(FUTURE_LAST_SUCCESS)
    assert isinstance(item["is_stale"], bool)


def test_null_delay_departure_exposes_null_delay_and_no_real_time(
    client, seed_departures, departure_factory
):
    """REQ-014: a departure without prognosis has delay_seconds null, has_real_time false."""
    departure = departure_factory(
        station_id=STATION_ID,
        line="IR 13",
        destination="Chur",
        planned=FUTURE_START,
        expected=None,
        delay_seconds=None,
        last_success_at=FUTURE_LAST_SUCCESS,
    )
    seed_departures([departure])

    items = get_board(client)["departures"]
    assert len(items) == 1
    item = items[0]

    assert "delay_seconds" in item
    assert item["delay_seconds"] is None
    assert item["has_real_time"] is False
    assert item["expected_departure"] is None


def test_cancelled_departure_is_returned_with_cancelled_true(
    client, seed_departures, departure_factory
):
    """REQ-014: a cancelled departure stays on the board and is flagged cancelled."""
    cancelled = departure_factory(
        station_id=STATION_ID,
        line="RE 8",
        destination="Romanshorn",
        planned=FUTURE_START,
        cancelled=True,
        delay_seconds=0,
        last_success_at=FUTURE_LAST_SUCCESS,
    )
    regular = departure_factory(
        station_id=STATION_ID,
        line="IR 13",
        destination="Chur",
        planned=FUTURE_START + timedelta(minutes=5),
        last_success_at=FUTURE_LAST_SUCCESS,
    )
    seed_departures([cancelled, regular])

    items = get_board(client)["departures"]
    assert len(items) == 2
    by_line = {item["line"]: item for item in items}
    assert by_line["RE 8"]["cancelled"] is True
    assert by_line["IR 13"]["cancelled"] is False


# ---------------------------------------------------------------------------
# REQ-007 / REQ-012 / NFR-004 - graceful degradation while the upstream is down
# ---------------------------------------------------------------------------


def test_serves_persisted_board_as_stale_while_upstream_is_down(
    client, seed_departures, departure_factory
):
    """REQ-007, REQ-012: the 12 stored departures are served with is_stale true."""
    departures = series(
        departure_factory,
        12,
        start=FUTURE_START,
        last_success_at=OUTAGE_LAST_SUCCESS,
    )
    seed_departures(departures)

    body = get_board(client)

    assert len(body["departures"]) == 12
    assert body["is_stale"] is True
    assert body["last_success_at"] == "2025-03-04T10:00:00Z"
    for item in body["departures"]:
        assert item["last_success_at"] == "2025-03-04T10:00:00Z"
        assert item["is_stale"] is True


def test_rest_endpoints_answer_200_during_the_upstream_outage(
    client, seed_departures, departure_factory
):
    """NFR-004: every read endpoint keeps answering HTTP 200 during an outage."""
    seed_departures(
        series(
            departure_factory,
            12,
            start=FUTURE_START,
            last_success_at=OUTAGE_LAST_SUCCESS,
        )
    )

    for path in (
        "/stations",
        f"/stations/{STATION_ID}/departures",
        "/stats/delays",
    ):
        for _ in range(3):
            response = client.get(path)
            assert response.status_code == 200, f"{path} -> {response.status_code}"


# ---------------------------------------------------------------------------
# REQ-012 - the 90 second staleness rule
# ---------------------------------------------------------------------------


def test_board_is_stale_when_last_success_is_older_than_ninety_seconds(
    client, seed_departures, departure_factory, last_success_stale
):
    """REQ-012: a board older than 90 seconds is served with is_stale = true."""
    last_success = last_success_stale.replace(microsecond=0)
    seed_departures(
        series(
            departure_factory,
            3,
            start=FUTURE_START,
            last_success_at=last_success,
        )
    )

    body = get_board(client)

    assert body["is_stale"] is True
    assert body["last_success_at"] == iso_z(last_success)
    assert len(body["departures"]) == 3
    for item in body["departures"]:
        assert item["is_stale"] is True
        assert item["last_success_at"] == iso_z(last_success)


def test_board_is_fresh_when_last_success_is_thirty_seconds_old(
    client, seed_departures, departure_factory
):
    """REQ-012: a board whose last successful poll is 30 seconds old is not stale."""
    last_success = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=30)
    seed_departures(
        series(
            departure_factory,
            3,
            start=FUTURE_START,
            last_success_at=last_success,
        )
    )

    body = get_board(client)

    assert body["is_stale"] is False
    assert body["last_success_at"] == iso_z(last_success)
    assert len(body["departures"]) == 3
    for item in body["departures"]:
        assert item["is_stale"] is False
        assert item["last_success_at"] == iso_z(last_success)


# ---------------------------------------------------------------------------
# NFR-002 - latency with a full production-sized table
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_large_board_stays_within_the_latency_budget(
    client, seed_departures, departure_factory
):
    """NFR-002: 50000 stored rows still answer within 300 ms p95 and 1000 ms max."""
    per_station = 50_000 // len(STATION_IDS)
    rows: list[Any] = []
    for station_id in STATION_IDS:
        rows.extend(
            series(
                departure_factory,
                per_station,
                start=FUTURE_START,
                step_minutes=1,
                station_id=station_id,
            )
        )
    assert len(rows) == 50_000
    seed_departures(rows)

    durations: list[float] = []
    for _ in range(20):
        started = time.perf_counter()
        body = get_board(client)
        durations.append(time.perf_counter() - started)
        assert len(body["departures"]) == BOARD_LIMIT

    ordered = sorted(durations)
    p95_index = max(0, math.ceil(0.95 * len(ordered)) - 1)

    assert ordered[p95_index] <= 0.300
    assert max(durations) <= 1.000
