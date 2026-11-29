"""Chaos and graceful-degradation acceptance tests.

Traces to:

* REQ-032 - chaos test for upstream failures: the injected upstream answers
  HTTP 500 / times out for the whole run, the retry intervals grow and stay
  bounded, the circuit breaker opens and later admits exactly one probe.
* REQ-012 - while the upstream is down the API keeps returning the last known
  board with ``is_stale`` and the timestamp of the last successful poll.
* NFR-004 - no REST endpoint answers with a 5xx during the outage.

Everything runs in-process (``httpx.MockTransport`` and the SQLite database
created by ``conftest.py``); nothing sleeps and nothing touches the network.
The two ``last_success_*`` scenarios use a ``now`` relative timestamp on
purpose - the 90 second staleness window can only be exercised against the
real clock.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from ostschweiz_live.services.backoff_circuit_breaker import BackoffCircuitBreaker
from ostschweiz_live.services.stationboard_client import (
    StationboardClient,
    StationboardUnavailable,
)

UTC = timezone.utc

#: Station id used throughout this module ("gss", as named by REQ-012).
STATION_ID = "gss"
#: The upstream id that this station is configured with.
UPSTREAM_ID = "8506302"
#: The real upstream endpoint, used only to build request URLs.
UPSTREAM_BASE_URL = "https://transport.opendata.ch/v1/stationboard"

FAILURE_THRESHOLD = 5
OPEN_SECONDS = 60
MAX_BACKOFF_SECONDS = 60.0
JITTER_RATIO = 0.2
#: Upper bound for any jittered backoff value (60 s plus 20 %).
MAX_JITTERED_BACKOFF = MAX_BACKOFF_SECONDS * (1 + JITTER_RATIO)

#: The five default stations (REQ-013) plus the station used by REQ-012.
DEFAULT_STATION_ENTRIES: tuple[dict[str, str], ...] = (
    {"id": "st-gallen", "name": "St. Gallen", "upstream_id": "8506302"},
    {"id": "wil-sg", "name": "Wil SG", "upstream_id": "8506200"},
    {"id": "rorschach", "name": "Rorschach", "upstream_id": "8506311"},
    {"id": "buchs-sg", "name": "Buchs SG", "upstream_id": "8506321"},
    {"id": "heerbrugg", "name": "Heerbrugg", "upstream_id": "8506324"},
)
CHAOS_STATION_ENTRY: dict[str, str] = {
    "id": STATION_ID,
    "name": "St. Gallen",
    "upstream_id": UPSTREAM_ID,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_iso(value: str) -> datetime:
    """Parse an API timestamp (``...Z`` or ``...+00:00``) into aware UTC."""
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _assert_same_instant(actual: str, expected: datetime, tolerance_seconds: float = 1.0) -> None:
    """Assert that ``actual`` denotes (almost) the same instant as ``expected``."""
    delta = abs((_parse_iso(actual) - expected.astimezone(UTC)).total_seconds())
    assert delta <= tolerance_seconds, f"{actual!r} is not {expected!r} (delta {delta}s)"


def _departures_of(body: dict[str, Any]) -> list[Any]:
    """Return the departure list of a board payload."""
    for key in ("departures", "board"):
        value = body.get(key)
        if isinstance(value, list):
            return value
    raise AssertionError(f"board payload has no departure list: {sorted(body)}")


def _board_rows(
    departure_factory: Callable[..., Any],
    *,
    start: datetime,
    last_success_at: datetime | None,
    count: int = 12,
    delay_seconds: int | None = 60,
    station_id: str = STATION_ID,
) -> list[Any]:
    """Build ``count`` distinct upcoming departures of one station."""
    return [
        departure_factory(
            station_id=station_id,
            line="IR 13",
            destination="Chur",
            planned=start + timedelta(minutes=5 * index),
            delay_seconds=delay_seconds,
            last_success_at=last_success_at,
        )
        for index in range(count)
    ]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def chaos_config_path(tmp_path: Path) -> Path:
    """A station configuration that contains 'gss' next to the five defaults."""
    entries = [dict(entry) for entry in DEFAULT_STATION_ENTRIES]
    entries.append(dict(CHAOS_STATION_ENTRY))
    path = tmp_path / "chaos_stations.json"
    path.write_text(json.dumps({"stations": entries}), encoding="utf-8")
    return path


@pytest.fixture
def chaos_client(client_factory, chaos_config_path: Path):
    """API app on the shared SQLite database, configured with station 'gss'."""
    return client_factory(chaos_config_path)


@pytest.fixture
def last_success_thirty_seconds_ago() -> datetime:
    """REQ-012: a poll 30 seconds old, i.e. clearly inside the 90 s window."""
    return datetime.now(UTC) - timedelta(seconds=30)


# ---------------------------------------------------------------------------
# REQ-012 / NFR-004: the read model degrades gracefully
# ---------------------------------------------------------------------------


def test_serves_last_known_board_as_stale_while_upstream_is_down(
    chaos_client,
    seed_departures,
    departure_factory,
    last_success_stale,
    now,
):
    """REQ-012: the last 12 departures are served stale instead of an error."""
    rows = _board_rows(
        departure_factory,
        start=now + timedelta(minutes=10),
        last_success_at=last_success_stale,
    )
    assert len(rows) == 12
    seed_departures(rows)

    response = chaos_client.get(f"/stations/{STATION_ID}/departures")

    assert response.status_code == 200
    body = response.json()
    assert body["is_stale"] is True
    assert len(_departures_of(body)) == 12
    _assert_same_instant(body["last_success_at"], last_success_stale)


def test_last_success_thirty_seconds_ago_is_not_stale(
    chaos_client,
    seed_departures,
    departure_factory,
    last_success_thirty_seconds_ago,
    now,
):
    """REQ-012: a board whose last successful poll is 30 s old is not stale."""
    seed_departures(
        _board_rows(
            departure_factory,
            start=now + timedelta(minutes=10),
            last_success_at=last_success_thirty_seconds_ago,
            count=3,
        )
    )

    response = chaos_client.get(f"/stations/{STATION_ID}/departures")

    assert response.status_code == 200
    body = response.json()
    assert body["is_stale"] is False
    _assert_same_instant(body["last_success_at"], last_success_thirty_seconds_ago)


def test_last_success_older_than_ninety_seconds_is_stale(
    chaos_client,
    seed_departures,
    departure_factory,
    last_success_stale,
    now,
):
    """REQ-012: a board whose last successful poll is older than 90 s is stale."""
    seed_departures(
        _board_rows(
            departure_factory,
            start=now + timedelta(minutes=10),
            last_success_at=last_success_stale,
            count=3,
        )
    )

    body = chaos_client.get(f"/stations/{STATION_ID}/departures").json()

    assert body["is_stale"] is True
    _assert_same_instant(body["last_success_at"], last_success_stale)


def test_all_read_endpoints_answer_http_200_during_an_upstream_outage(
    chaos_client,
    seed_departures,
    departure_factory,
    last_success_stale,
    now,
):
    """NFR-004: no REST endpoint returns 5xx while the upstream is unavailable."""
    seed_departures(
        _board_rows(
            departure_factory,
            start=now + timedelta(minutes=10),
            last_success_at=last_success_stale,
        )
    )

    paths = (
        "/stations",
        f"/stations/{STATION_ID}/departures",
        "/stats/delays",
        "/health",
    )
    for _repeat in range(5):
        for path in paths:
            response = chaos_client.get(path)
            assert response.status_code == 200, f"{path} answered {response.status_code}"

    stations = chaos_client.get("/stations").json()
    assert isinstance(stations, list)
    assert STATION_ID in {entry["id"] for entry in stations}

    stats = chaos_client.get("/stats/delays", params={"station": STATION_ID, "hours": 24})
    assert stats.status_code == 200
    assert isinstance(stats.json(), list)


def test_ingest_health_endpoint_answers_http_200_during_an_outage(ingest_client):
    """NFR-004: the ingest container's REST endpoint never answers 5xx either."""
    response = ingest_client.get("/health")

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# REQ-032: retry backoff and circuit breaker under permanent upstream failure
# ---------------------------------------------------------------------------


def test_repeated_upstream_500s_grow_the_retry_interval_and_open_the_breaker(
    fake_upstream,
    chaos_client,
    seed_departures,
    departure_factory,
    last_success_stale,
    now,
):
    """REQ-032: 500s grow the retry delay, open the breaker, the API stays 200."""
    # The injected upstream answers HTTP 500 for every single call.
    fake_upstream.fail(status_code=500)
    seed_departures(
        _board_rows(
            departure_factory,
            start=now + timedelta(minutes=10),
            last_success_at=last_success_stale,
        )
    )

    async def _outage() -> tuple[list[float], bool]:
        async with StationboardClient(
            base_url=UPSTREAM_BASE_URL, client=fake_upstream.async_client()
        ) as station_client:
            breaker = BackoffCircuitBreaker(
                failure_threshold=FAILURE_THRESHOLD, open_seconds=OPEN_SECONDS
            )
            delays: list[float] = []
            for attempt in range(1, FAILURE_THRESHOLD + 1):
                assert breaker.allow_request(STATION_ID) is True
                with pytest.raises(StationboardUnavailable):
                    await station_client.fetch_stationboard(UPSTREAM_ID)
                breaker.record_failure(STATION_ID)
                delays.append(breaker.next_delay(attempt))
            return delays, bool(breaker.allow_request(STATION_ID))

    delays, still_allowed = asyncio.run(_outage())

    # Every attempt really reached the (failing) upstream.
    assert len(fake_upstream.requests) == FAILURE_THRESHOLD
    # The circuit breaker engaged after five consecutive failures.
    assert still_allowed is False
    # Retry intervals increase and stay bounded by the 60 s cap plus jitter.
    assert delays == sorted(delays)
    assert delays[0] < delays[-1]
    assert all(0 < delay <= MAX_JITTERED_BACKOFF for delay in delays)

    # ... and the API keeps serving the last known board while this happens.
    response = chaos_client.get(f"/stations/{STATION_ID}/departures")
    assert response.status_code == 200
    body = response.json()
    assert body["is_stale"] is True
    assert len(_departures_of(body)) == 12
    _assert_same_instant(body["last_success_at"], last_success_stale)


def test_open_breaker_admits_exactly_one_probe_and_closes_on_success(monkeypatch):
    """REQ-032: after 60 s the open breaker lets exactly one probe through."""
    clock = [10_000.0]
    monkeypatch.setattr(
        BackoffCircuitBreaker, "_now", staticmethod(lambda: clock[0])
    )
    breaker = BackoffCircuitBreaker(
        failure_threshold=FAILURE_THRESHOLD, open_seconds=OPEN_SECONDS
    )

    for _failure in range(FAILURE_THRESHOLD):
        breaker.record_failure(STATION_ID)

    # The circuit is open: no request is allowed while the window runs.
    assert not breaker.allow_request(STATION_ID)
    clock[0] += OPEN_SECONDS - 1
    assert not breaker.allow_request(STATION_ID)

    # The open window elapsed: exactly one probe is admitted.
    clock[0] += 2
    assert breaker.allow_request(STATION_ID)
    assert not breaker.allow_request(STATION_ID)

    # The probe succeeded, so the circuit closes again.
    breaker.record_success(STATION_ID)
    assert breaker.allow_request(STATION_ID)

    # A failed probe re-opens the circuit for another full window.
    for _failure in range(FAILURE_THRESHOLD):
        breaker.record_failure(STATION_ID)
    assert not breaker.allow_request(STATION_ID)
    clock[0] += OPEN_SECONDS + 1
    assert breaker.allow_request(STATION_ID)
    breaker.record_failure(STATION_ID)  # the single probe failed again
    assert not breaker.allow_request(STATION_ID)


def test_breaker_opens_per_station():
    """REQ-032: a failing station does not block the healthy stations."""
    breaker = BackoffCircuitBreaker(
        failure_threshold=FAILURE_THRESHOLD, open_seconds=OPEN_SECONDS
    )

    for _failure in range(FAILURE_THRESHOLD):
        breaker.record_failure(STATION_ID)

    assert not breaker.allow_request(STATION_ID)
    assert breaker.allow_request("wil-sg")


def test_upstream_timeout_is_reported_as_unavailable(mock_transport_factory):
    """REQ-032: never-responding upstream calls surface as StationboardUnavailable."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream did not answer in time")

    transport = mock_transport_factory(handler)

    async def _call() -> None:
        async with httpx.AsyncClient(transport=transport) as http_client:
            async with StationboardClient(
                base_url=UPSTREAM_BASE_URL, client=http_client
            ) as station_client:
                with pytest.raises(StationboardUnavailable):
                    await station_client.fetch_stationboard(UPSTREAM_ID)

    asyncio.run(_call())


# ---------------------------------------------------------------------------
# REQ-032 / REQ-012: recovery
# ---------------------------------------------------------------------------


def test_recovery_clears_the_stale_flag_without_a_restart(
    chaos_client,
    seed_departures,
    departure_factory,
    last_success_stale,
    now,
):
    """REQ-032: the next successful poll makes is_stale false, no restart needed."""
    start = now + timedelta(minutes=10)
    seed_departures(
        _board_rows(
            departure_factory,
            start=start,
            last_success_at=last_success_stale,
            delay_seconds=60,
        )
    )

    before = chaos_client.get(f"/stations/{STATION_ID}/departures")
    assert before.status_code == 200
    assert before.json()["is_stale"] is True

    # The upstream recovered: the next poll updates the known departures with a
    # fresh prognosis and a fresh last_success_at, and announces one more train.
    recovered_at = datetime.now(UTC) - timedelta(seconds=5)
    refreshed = _board_rows(
        departure_factory,
        start=start,
        last_success_at=recovered_at,
        delay_seconds=300,
    )
    refreshed.append(
        departure_factory(
            station_id=STATION_ID,
            line="REX 7",
            destination="Winterthur",
            planned=now + timedelta(minutes=90),
            delay_seconds=300,
            last_success_at=recovered_at,
        )
    )
    seed_departures(refreshed)

    after = chaos_client.get(f"/stations/{STATION_ID}/departures")

    assert after.status_code == 200
    body = after.json()
    assert body["is_stale"] is False
    assert len(_departures_of(body)) == 13
    _assert_same_instant(body["last_success_at"], recovered_at)
