"""End-to-end ingest acceptance tests (REQ-001, REQ-002, REQ-003, REQ-006,
REQ-008, REQ-009, REQ-010, REQ-011, REQ-030, NFR-003, NFR-005).

The tests drive the real ``IngestService`` built from the wired core components
against a scripted upstream served purely in-process through
``httpx.MockTransport``.  Every test gets its own SQLite database (via the
``database_url`` fixture) and writes its own station configuration file, so no
test depends on execution order or on the wall clock for the data itself.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

from ostschweiz_live.app import create_app
from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.domain.station_config import StationConfig
from ostschweiz_live.services.backoff_circuit_breaker import BackoffCircuitBreaker
from ostschweiz_live.services.ingest_service import IngestService
from ostschweiz_live.services.stationboard_client import (
    StationboardClient,
    StationboardUnavailable,
)
from ostschweiz_live.wiring import build_core

UTC = timezone.utc
CET = timezone(timedelta(hours=1))   # Swiss winter time (UTC+1)
CEST = timezone(timedelta(hours=2))  # Swiss summer time (UTC+2)

GSS = "gss"
GSS_UP = "8506302"
WITTENBACH = "wittenbach"
WITTENBACH_UP = "8506303"

_MISSING = object()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def write_config(tmp_path: Path, entries: list[dict[str, str]]) -> Path:
    """Write a station configuration file and return its path."""
    path = tmp_path / "stations.json"
    path.write_text(json.dumps({"stations": entries}, indent=2), encoding="utf-8")
    return path


def station_entries(pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
    """Build configuration entries from ``(station id, upstream id)`` pairs."""
    return [
        {"id": sid, "name": sid.replace("-", " ").title(), "upstream_id": upstream}
        for sid, upstream in pairs
    ]


def raw_departure(
    *,
    line: str = "IR 13",
    destination: str = "Chur",
    departure: str,
    prognosis: str | None = None,
    cancelled: bool = False,
    station_id: str = GSS_UP,
    station_name: str = "Gossau SG",
) -> dict[str, Any]:
    """Build a single raw stationboard entry with an explicit upstream offset."""
    stop: dict[str, Any] = {
        "station": {"id": station_id, "name": station_name},
        "departure": departure,
    }
    entry: dict[str, Any] = {
        "name": line,
        "category": line.split(" ", 1)[0],
        "number": line.split(" ", 1)[1] if " " in line else "",
        "to": destination,
        "stop": stop,
    }
    if prognosis is not None:
        stop["prognosis"] = {"departure": prognosis}
    if cancelled:
        entry["cancelled"] = True
        stop["cancelled"] = True
    return entry


def raw_payload(
    *entries: dict[str, Any],
    station_id: str = GSS_UP,
    station_name: str = "Gossau SG",
) -> dict[str, Any]:
    return {
        "station": {"id": station_id, "name": station_name},
        "stationboard": [dict(entry) for entry in entries],
    }


def _find_key(obj: Any, key: str) -> Any:
    """Return the first value stored under ``key`` anywhere inside ``obj``."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not _MISSING:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key(item, key)
            if found is not _MISSING:
                return found
    return _MISSING


def _departures_from_response(body: Any) -> list[dict[str, Any]] | None:
    """Extract the departure list from a board response, tolerating the wrapper key."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in ("departures", "board", "items", "data"):
            value = body.get(key)
            if isinstance(value, list):
                return value
    return None


# ---------------------------------------------------------------------------
# Wired ingest environment built from the public factories
# ---------------------------------------------------------------------------


class IngestEnvironment:
    def __init__(
        self,
        *,
        core: Any,
        service: IngestService,
        client: StationboardClient,
        published: list[tuple[str, Any]],
        api_client: TestClient | None,
    ) -> None:
        self.core = core
        self.service = service
        self.client = client
        self.published = published
        self.api_client = api_client


@contextmanager
def open_ingest_environment(
    database_url: str,
    config_path: Path | str,
    *,
    client_factory: Callable[[], StationboardClient],
    breaker: BackoffCircuitBreaker | None = None,
    now: datetime | None = None,
    with_api: bool = False,
    poll_interval_seconds: float = 30.0,
) -> Iterator[IngestEnvironment]:
    """Wire a core on ``database_url`` plus an :class:`IngestService` for the tests."""
    core = build_core(database_url, str(config_path), "")

    published: list[tuple[str, Any]] = []

    async def _record_publish(station_id: str, payload: Any) -> None:
        published.append((station_id, payload))

    # Capture every departure the service would fan out to Redis.
    core.redis_bus.publish_change = _record_publish  # type: ignore[assignment]

    client = client_factory()
    registry = StationConfig(path=str(config_path))
    normalizer = DepartureNormalizer(now=(lambda: now) if now is not None else None)
    service = IngestService(
        station_config=registry,
        client=client,
        normalizer=normalizer,
        breaker=breaker if breaker is not None else BackoffCircuitBreaker(),
        departure_repository=core.departure_repository,
        delay_stats_repository=core.delay_stats_repository,
        redis_bus=core.redis_bus,
        retention_job=None,
        poll_interval_seconds=poll_interval_seconds,
        now=(lambda: now) if now is not None else None,
    )

    api_client: TestClient | None = None
    if with_api:
        app = create_app(
            database_url=database_url,
            station_config_path=str(config_path),
            redis_url="",
        )
        api_client = TestClient(app)
        api_client.__enter__()

    env = IngestEnvironment(
        core=core, service=service, client=client, published=published, api_client=api_client
    )
    try:
        yield env
    finally:
        if api_client is not None:
            api_client.__exit__(None, None, None)
        core.close()


def open_fake_upstream_env(
    database_url: str,
    config_path: Path | str,
    fake_upstream: Any,
    **kwargs: Any,
):
    """Convenience wrapper wiring a client bound to the scripted ``FakeUpstream``."""
    return open_ingest_environment(
        database_url,
        config_path,
        client_factory=lambda: StationboardClient(client=fake_upstream.async_client()),
        **kwargs,
    )


def drive_loop(service: IngestService, *, real_seconds: float, timeout: float = 2.0) -> None:
    """Run the real poll loop for ``real_seconds`` and stop it again."""

    async def _scenario() -> None:
        task = asyncio.ensure_future(service.run())
        await asyncio.sleep(real_seconds)
        try:
            await service.stop()
        except asyncio.CancelledError:
            pass
        if task.done():
            try:
                await task
            except BaseException:  # pragma: no cover - defensive
                pass
            return
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()
            try:
                await task
            except BaseException:  # pragma: no cover - defensive
                pass

    asyncio.run(_scenario())


# ---------------------------------------------------------------------------
# REQ-001 - poll every configured station repeatedly
# ---------------------------------------------------------------------------


def test_poll_loop_requests_every_station_at_least_twice(tmp_path, database_url, fake_upstream):
    """REQ-001: over a simulated window every configured station is polled at least twice."""
    pairs = [
        (GSS, GSS_UP),
        (WITTENBACH, WITTENBACH_UP),
        ("rorschach", "8506311"),
        ("buchs-sg", "8506321"),
        ("heerbrugg", "8506324"),
    ]
    config = write_config(tmp_path, station_entries(pairs))

    with open_fake_upstream_env(
        database_url, config, fake_upstream, poll_interval_seconds=0.01
    ) as env:
        drive_loop(env.service, real_seconds=0.3)

    for _sid, upstream in pairs:
        assert fake_upstream.requested_stations.count(upstream) >= 2, (
            f"station {upstream!r} was polled fewer than twice"
        )
    assert len(fake_upstream.requests) >= 10


# ---------------------------------------------------------------------------
# REQ-002 - 10 second request timeout counted as a failed attempt
# ---------------------------------------------------------------------------


def test_stationboard_client_uses_ten_second_timeout():
    """REQ-002: the stationboard client is configured with a 10 second timeout."""
    client = StationboardClient()
    assert client.timeout_seconds == 10.0
    timeout = client._build_timeout()
    assert timeout.connect == 10.0
    assert timeout.read == 10.0


def test_timed_out_request_is_counted_as_a_breaker_failure(
    tmp_path, database_url, mock_transport_factory
):
    """REQ-002: a request that times out is a failed attempt counted by the circuit breaker."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream did not respond within 10 s", request=request)

    transport = mock_transport_factory(handler)
    breaker = BackoffCircuitBreaker()

    def factory() -> StationboardClient:
        return StationboardClient(
            client=httpx.AsyncClient(
                transport=transport, base_url="https://transport.opendata.ch/v1"
            )
        )

    with open_ingest_environment(
        database_url, config, client_factory=factory, breaker=breaker
    ) as env:

        async def scenario() -> None:
            with pytest.raises(StationboardUnavailable):
                await env.client.fetch_stationboard(GSS_UP)
            for _ in range(5):
                await env.service.poll_station(GSS)

        asyncio.run(scenario())

    # Five timed-out attempts open the circuit, proving they were counted.
    assert breaker.allow_request(GSS) is False


# ---------------------------------------------------------------------------
# REQ-003 - normalize all timestamps to UTC with a 'Z' suffix
# ---------------------------------------------------------------------------


def test_to_utc_iso_converts_requirement_examples():
    """REQ-003: winter, summer and both ambiguous autumn-hour offsets yield the required Z strings."""
    assert DepartureNormalizer.to_utc_iso(datetime(2025, 3, 4, 8, 15, tzinfo=CET)) == (
        "2025-03-04T07:15:00Z"
    )
    assert DepartureNormalizer.to_utc_iso(datetime(2025, 10, 26, 2, 30, tzinfo=CEST)) == (
        "2025-10-26T00:30:00Z"
    )
    assert DepartureNormalizer.to_utc_iso(datetime(2025, 10, 26, 2, 30, tzinfo=CET)) == (
        "2025-10-26T01:30:00Z"
    )
    assert DepartureNormalizer.to_utc_iso(datetime(2025, 3, 4, 0, 5, tzinfo=CET)) == (
        "2025-03-03T23:05:00Z"
    )


def test_planned_and_expected_departures_are_stored_as_utc_z(
    tmp_path, database_url, fake_upstream
):
    """REQ-003: a '+0100' departure is stored as a 'Z' timestamp with the derived delay."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    payload = raw_payload(
        raw_departure(
            line="IR 13",
            destination="Chur",
            departure="2030-03-04T08:15:00+0100",
            prognosis="2030-03-04T08:18:00+0100",
        )
    )
    fake_upstream.set_stationboard(GSS_UP, payload)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=datetime(2030, 3, 4, 6, 0, tzinfo=UTC)
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 200)

    assert len(rows) == 1
    row = rows[0]
    assert DepartureNormalizer.to_utc_iso(row.planned_departure) == "2030-03-04T07:15:00Z"
    assert row.expected_departure is not None
    assert DepartureNormalizer.to_utc_iso(row.expected_departure) == "2030-03-04T07:18:00Z"
    assert row.delay_seconds == 180


def test_winter_and_summer_departures_are_distinct_utc_records(
    tmp_path, database_url, fake_upstream
):
    """REQ-003: the same wall-clock departure in CET and CEST becomes two distinct UTC records."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    payload = raw_payload(
        raw_departure(line="IR 13", destination="Chur", departure="2030-01-07T09:10:00+0100"),
        raw_departure(line="IR 13", destination="Chur", departure="2030-07-08T09:10:00+0200"),
    )
    fake_upstream.set_stationboard(GSS_UP, payload)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=datetime(2030, 1, 7, 6, 0, tzinfo=UTC)
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 200)

    assert len(rows) == 2
    planned = sorted(DepartureNormalizer.to_utc_iso(row.planned_departure) for row in rows)
    assert "2030-01-07T08:10:00Z" in planned
    assert "2030-07-08T07:10:00Z" in planned


def test_ambiguous_autumn_hour_offsets_are_distinct_utc_records(
    tmp_path, database_url, fake_upstream
):
    """REQ-003: the two ambiguous autumn-hour offsets are stored as two distinct UTC records."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    payload = raw_payload(
        raw_departure(line="IR 13", destination="Chur", departure="2030-10-27T02:30:00+0200"),
        raw_departure(line="IR 13", destination="Chur", departure="2030-10-27T02:30:00+0100"),
    )
    fake_upstream.set_stationboard(GSS_UP, payload)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=datetime(2030, 10, 26, 22, 0, tzinfo=UTC)
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 200)

    assert len(rows) == 2
    planned = sorted(DepartureNormalizer.to_utc_iso(row.planned_departure) for row in rows)
    assert "2030-10-27T00:30:00Z" in planned
    assert "2030-10-27T01:30:00Z" in planned


def test_near_midnight_departure_is_stored_as_utc_and_visible_on_the_board(
    tmp_path, database_url, fake_upstream
):
    """REQ-003: a just-after-midnight local departure is stored in UTC and appears on the board."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    payload = raw_payload(
        raw_departure(line="IR 13", destination="Chur", departure="2030-01-08T00:05:00+0100")
    )
    fake_upstream.set_stationboard(GSS_UP, payload)

    with open_fake_upstream_env(
        database_url,
        config,
        fake_upstream,
        now=datetime(2030, 1, 7, 22, 0, tzinfo=UTC),
        with_api=True,
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 200)
        response = env.api_client.get(f"/stations/{GSS}/departures")

    assert len(rows) == 1
    assert DepartureNormalizer.to_utc_iso(rows[0].planned_departure) == "2030-01-07T23:05:00Z"

    assert response.status_code == 200
    departures = _departures_from_response(response.json())
    assert departures is not None
    planned_on_board = [_find_key(dep, "planned_departure") for dep in departures]
    assert "2030-01-07T23:05:00Z" in planned_on_board


# ---------------------------------------------------------------------------
# REQ-006 / REQ-008 - persistence, deduplication and fan-out
# ---------------------------------------------------------------------------


def test_poll_persists_twelve_departures_visible_on_the_board(
    tmp_path, database_url, fake_upstream, stationboard
):
    """REQ-006: a poll with twelve departures stores twelve rows, visible on the board."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    start = datetime(2030, 1, 7, 10, 0, tzinfo=CET)
    entries = [
        stationboard.entry(
            line="IR 13", destination="Chur", planned=start + timedelta(minutes=5 * i)
        )
        for i in range(12)
    ]
    fake_upstream.set_stationboard(GSS_UP, stationboard.payload(*entries))

    with open_fake_upstream_env(
        database_url,
        config,
        fake_upstream,
        now=datetime(2030, 1, 7, 8, 0, tzinfo=UTC),
        with_api=True,
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 200)
        response = env.api_client.get(f"/stations/{GSS}/departures")

    assert len(rows) == 12
    assert response.status_code == 200
    departures = _departures_from_response(response.json())
    assert departures is not None
    assert len(departures) == 12


def test_repeated_poll_updates_single_row_and_publishes_changed_delay(
    tmp_path, database_url, fake_upstream, stationboard
):
    """REQ-006/REQ-008: a changed prognosis keeps one row and publishes the new delay once."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    planned = datetime(2030, 1, 7, 10, 10, tzinfo=CET)
    now = datetime(2030, 1, 7, 8, 0, tzinfo=UTC)
    first = stationboard.payload(
        stationboard.entry(line="IR 13", destination="Chur", planned=planned, prognosis=planned)
    )
    second = stationboard.payload(
        stationboard.entry(
            line="IR 13",
            destination="Chur",
            planned=planned,
            prognosis=planned + timedelta(seconds=180),
        )
    )
    fake_upstream.set_stationboard(GSS_UP, first)

    with open_fake_upstream_env(database_url, config, fake_upstream, now=now) as env:

        async def scenario() -> None:
            await env.service.poll_station(GSS)
            env.published.clear()
            fake_upstream.set_stationboard(GSS_UP, second)
            await env.service.poll_station(GSS)

        asyncio.run(scenario())
        rows = env.core.departure_repository.find_upcoming(GSS, 200)

    assert len(rows) == 1
    assert rows[0].delay_seconds == 180

    assert len(env.published) == 1
    station_id, payload = env.published[0]
    assert station_id == GSS
    assert _find_key(payload, "delay_seconds") == 180


def test_identical_poll_publishes_nothing(tmp_path, database_url, fake_upstream, stationboard):
    """REQ-008: a poll returning exactly the same data publishes nothing for the station channel."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    planned = datetime(2030, 1, 7, 10, 10, tzinfo=CET)
    payload = stationboard.payload(
        stationboard.entry(line="IR 13", destination="Chur", planned=planned, prognosis=planned)
    )
    fake_upstream.set_stationboard(GSS_UP, payload)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=datetime(2030, 1, 7, 8, 0, tzinfo=UTC)
    ) as env:

        async def scenario() -> None:
            await env.service.poll_station(GSS)
            env.published.clear()
            await env.service.poll_station(GSS)  # identical data

        asyncio.run(scenario())

    assert env.published == []


def test_departures_ten_minutes_apart_are_two_rows(tmp_path, database_url, fake_upstream):
    """REQ-006: two departures to the same destination 10 minutes apart are two rows."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    payload = raw_payload(
        raw_departure(line="IR 13", destination="Chur", departure="2030-03-04T08:15:00+0100"),
        raw_departure(line="IR 13", destination="Chur", departure="2030-03-04T08:25:00+0100"),
    )
    fake_upstream.set_stationboard(GSS_UP, payload)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=datetime(2030, 3, 4, 6, 0, tzinfo=UTC)
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 200)

    assert len(rows) == 2


def test_cancelled_departure_is_stored_with_cancelled_true(
    tmp_path, database_url, fake_upstream, stationboard
):
    """REQ-006: a cancelled departure is persisted with ``cancelled`` set to true."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    entry = stationboard.cancelled_entry(
        line="IR 13", destination="Chur", planned=datetime(2030, 3, 4, 8, 15, tzinfo=CET)
    )
    fake_upstream.set_stationboard(GSS_UP, stationboard.payload(entry))

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=datetime(2030, 3, 4, 6, 0, tzinfo=UTC)
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 200)

    assert len(rows) == 1
    assert rows[0].cancelled is True


# ---------------------------------------------------------------------------
# REQ-009 - exponential backoff with plus/minus 20 % jitter
# ---------------------------------------------------------------------------


def test_backoff_delays_double_with_bounded_jitter():
    """REQ-009: the first retry waits about 1 s and the second about 2 s, within the jitter bounds."""
    breaker = BackoffCircuitBreaker()
    for _ in range(50):
        assert 0.8 <= breaker.next_delay(1) <= 1.2
        assert 1.6 <= breaker.next_delay(2) <= 2.4
        assert 3.2 <= breaker.next_delay(3) <= 4.8


def test_backoff_is_capped_at_sixty_seconds_plus_jitter():
    """REQ-009: the backoff is capped at 60 s, so no retry interval ever exceeds 72 s."""
    breaker = BackoffCircuitBreaker()
    for _ in range(100):
        delay = breaker.next_delay(8)  # would be 128 s without the cap
        assert 48.0 <= delay <= 72.0


# ---------------------------------------------------------------------------
# REQ-010 - circuit breaker per station
# ---------------------------------------------------------------------------


def test_circuit_breaker_opens_for_sixty_seconds_then_single_probe(monkeypatch):
    """REQ-010: five failures open the circuit for 60 s, after which exactly one probe is allowed."""
    current = {"t": 500.0}
    monkeypatch.setattr(BackoffCircuitBreaker, "_now", staticmethod(lambda: current["t"]))
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)

    for _ in range(5):
        breaker.record_failure(GSS)

    assert breaker.allow_request(GSS) is False  # open: no request

    current["t"] += 59.0
    assert breaker.allow_request(GSS) is False  # still inside the 60 s window

    current["t"] += 2.0  # 61 s after opening
    assert breaker.allow_request(GSS) is True   # exactly one probe
    assert breaker.allow_request(GSS) is False  # no second probe before it resolves


def test_circuit_breaker_probe_success_resumes_polling(monkeypatch):
    """REQ-010: a successful probe closes the circuit and normal polling resumes."""
    current = {"t": 10.0}
    monkeypatch.setattr(BackoffCircuitBreaker, "_now", staticmethod(lambda: current["t"]))
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)

    for _ in range(5):
        breaker.record_failure(GSS)

    current["t"] += 61.0
    assert breaker.allow_request(GSS) is True  # the single probe

    breaker.record_success(GSS)

    assert breaker.allow_request(GSS) is True
    assert breaker.allow_request(GSS) is True


# ---------------------------------------------------------------------------
# REQ-011 - isolate station failures from each other
# ---------------------------------------------------------------------------


def test_failing_station_does_not_block_a_healthy_station(
    tmp_path, database_url, fake_upstream
):
    """REQ-011: a backing-off station does not stop a healthy station being polled repeatedly."""
    pairs = [(GSS, GSS_UP), (WITTENBACH, WITTENBACH_UP)]
    config = write_config(tmp_path, station_entries(pairs))
    fake_upstream.fail(GSS_UP, 500)  # gss fails, wittenbach stays 200

    with open_fake_upstream_env(
        database_url, config, fake_upstream, poll_interval_seconds=0.01
    ) as env:
        drive_loop(env.service, real_seconds=0.4)

    gss_requests = fake_upstream.requested_stations.count(GSS_UP)
    wittenbach_requests = fake_upstream.requested_stations.count(WITTENBACH_UP)

    assert wittenbach_requests >= 5           # healthy station keeps its cadence
    assert gss_requests <= 8                  # failing station is throttled
    assert wittenbach_requests > gss_requests


# ---------------------------------------------------------------------------
# NFR-003 - a delay change is visible without waiting for another poll
# ---------------------------------------------------------------------------


def test_changed_delay_is_published_and_reflected_on_the_board(
    tmp_path, database_url, fake_upstream, stationboard
):
    """NFR-003: a delay change is published to station:gss and visible on the board immediately."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    planned = datetime(2030, 1, 7, 10, 10, tzinfo=CET)
    now = datetime(2030, 1, 7, 8, 0, tzinfo=UTC)
    first = stationboard.payload(
        stationboard.entry(line="IR 13", destination="Chur", planned=planned, prognosis=planned)
    )
    second = stationboard.payload(
        stationboard.entry(
            line="IR 13",
            destination="Chur",
            planned=planned,
            prognosis=planned + timedelta(seconds=180),
        )
    )
    fake_upstream.set_stationboard(GSS_UP, first)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=now, with_api=True
    ) as env:

        async def scenario() -> None:
            await env.service.poll_station(GSS)
            env.published.clear()
            fake_upstream.set_stationboard(GSS_UP, second)
            await env.service.poll_station(GSS)

        asyncio.run(scenario())

        assert any(station_id == GSS for station_id, _ in env.published)

        response = env.api_client.get(f"/stations/{GSS}/departures")
        assert response.status_code == 200
        departures = _departures_from_response(response.json())

    assert departures is not None
    delays = [_find_key(dep, "delay_seconds") for dep in departures]
    assert 180 in delays


# ---------------------------------------------------------------------------
# NFR-005 - survive a long streak of upstream failures
# ---------------------------------------------------------------------------


def test_survives_one_hundred_failed_polls_then_recovers(
    tmp_path, database_url, fake_upstream, stationboard
):
    """NFR-005: 100 consecutive failed polls never crash the service, which then recovers."""
    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    planned = datetime(2030, 1, 7, 10, 10, tzinfo=CET)
    now = datetime(2030, 1, 7, 8, 0, tzinfo=UTC)
    fake_upstream.fail(GSS_UP, 500)
    # Keep the circuit closed so all 100 failures really reach the (failing) upstream.
    breaker = BackoffCircuitBreaker(failure_threshold=1000)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, breaker=breaker, now=now
    ) as env:

        async def scenario() -> None:
            for _ in range(100):
                await env.service.poll_station(GSS)  # must not raise
            fake_upstream.set_stationboard(
                GSS_UP,
                stationboard.payload(
                    stationboard.entry(line="IR 13", destination="Chur", planned=planned)
                ),
            )
            await env.service.poll_station(GSS)  # upstream recovered

        asyncio.run(scenario())
        rows = env.core.departure_repository.find_upcoming(GSS, 200)

    assert fake_upstream.requested_stations.count(GSS_UP) >= 100
    assert len(rows) >= 1


# ---------------------------------------------------------------------------
# REQ-030 - integration test with the recorded stationboard fixture
# ---------------------------------------------------------------------------


def test_recorded_fixture_poll_persists_expected_rows_and_publishes(
    tmp_path, database_url, fake_upstream, recorded_stationboard
):
    """REQ-030: the recorded St. Gallen response yields the expected rows and a Redis message."""
    entries = recorded_stationboard.get("stationboard")
    if entries is None:
        entries = recorded_stationboard.get("entries") or []
    expected = [
        entry
        for entry in entries
        if isinstance(entry, dict) and (entry.get("stop") or {}).get("departure")
    ]
    if not expected:
        pytest.skip("recorded fixture contains no departures")

    config = write_config(tmp_path, station_entries([(GSS, GSS_UP)]))
    fake_upstream.set_stationboard(GSS_UP, recorded_stationboard)

    # A poll time before the recorded departures so nothing looks like it is in the past.
    early = datetime(2020, 1, 1, tzinfo=UTC)

    with open_fake_upstream_env(
        database_url, config, fake_upstream, now=early
    ) as env:
        asyncio.run(env.service.poll_station(GSS))
        rows = env.core.departure_repository.find_upcoming(GSS, 1000)
        messages = [payload for station_id, payload in env.published if station_id == GSS]

    assert len(rows) == len(expected)
    assert messages, "expected at least one Redis message for a changed departure"
    assert len(messages) == len(expected)
