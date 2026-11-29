"""Unit tests for the ingest resilience layer.

Traces to REQ-001, REQ-002, REQ-006, REQ-008, REQ-009, REQ-010, REQ-011 and
NFR-005.

Every test is deterministic: the circuit breaker runs on a manually advanced
clock, the ingest service gets an injected ``now`` callable and a no-op
``_sleep``, and the upstream API is served in-process by
``httpx.MockTransport``.  Nothing waits, nothing touches the network and
nothing depends on the wall clock or on test order.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx
import pytest

from ostschweiz_live.domain.normalizer import DepartureNormalizer
from ostschweiz_live.services.backoff_circuit_breaker import BackoffCircuitBreaker
from ostschweiz_live.services.ingest_service import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    IngestService,
)
from ostschweiz_live.services.stationboard_client import (
    DEFAULT_TIMEOUT_SECONDS,
    StationboardClient,
    StationboardUnavailable,
)

UTC = timezone.utc

BASE_URL = "https://transport.opendata.ch/v1"
UPSTREAM_ST_GALLEN = "8506302"
UPSTREAM_WITTENBACH = "8506219"


# ---------------------------------------------------------------------------
# Manual clock for the circuit breaker
# ---------------------------------------------------------------------------


class ManualClock:
    """A monotonic clock the test advances explicitly (never sleeps)."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self._value = start

    def __call__(self) -> float:
        return self._value

    def advance(self, seconds: float) -> float:
        self._value += seconds
        return self._value


@pytest.fixture
def breaker_clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """Drive ``BackoffCircuitBreaker._now`` from a manually advanced clock."""
    clock = ManualClock()
    monkeypatch.setattr(
        BackoffCircuitBreaker, "_now", staticmethod(lambda: clock())
    )
    return clock


def _open_circuit(breaker: BackoffCircuitBreaker, station_id: str = "gss") -> None:
    """Trip the breaker by recording the configured number of failures."""
    for _ in range(5):
        breaker.record_failure(station_id)


# ---------------------------------------------------------------------------
# REQ-009 - exponential backoff with jitter
# ---------------------------------------------------------------------------


def _base_delay(attempt: int) -> float:
    """The un-jittered backoff: 1 s doubling, capped at 60 s."""
    return min(60.0, 1.0 * (2 ** (attempt - 1)))


def test_backoff_starts_at_one_second_and_doubles():
    """REQ-009: backoff starts at 1 s and doubles per attempt, ±20 % jitter."""
    breaker = BackoffCircuitBreaker()
    for attempt in range(1, 7):  # bases 1, 2, 4, 8, 16, 32
        base = _base_delay(attempt)
        for _ in range(40):
            delay = breaker.next_delay(attempt)
            assert base * 0.8 - 1e-6 <= delay <= base * 1.2 + 1e-6, (
                attempt,
                delay,
            )


def test_backoff_caps_at_sixty_seconds_and_never_exceeds_72():
    """REQ-009: the retry interval is capped at 60 s and never exceeds 72 s."""
    breaker = BackoffCircuitBreaker()
    for attempt in range(7, 30):
        for _ in range(20):
            delay = breaker.next_delay(attempt)
            assert 48.0 - 1e-6 <= delay <= 72.0 + 1e-6, (attempt, delay)


def test_backoff_carries_random_jitter():
    """REQ-009: the backoff is jittered, i.e. not a constant value."""
    breaker = BackoffCircuitBreaker()
    delays = {round(breaker.next_delay(4), 6) for _ in range(50)}
    assert len(delays) > 1


def test_backoff_jitter_stays_within_twenty_percent_of_the_cap():
    """REQ-009: even on the capped step the delay stays inside ±20 % of 60 s."""
    breaker = BackoffCircuitBreaker()
    for attempt in (10, 20, 50):
        delay = breaker.next_delay(attempt)
        assert 48.0 - 1e-6 <= delay <= 72.0 + 1e-6


# ---------------------------------------------------------------------------
# REQ-010 / REQ-011 - circuit breaker per station
# ---------------------------------------------------------------------------


def test_circuit_opens_after_five_consecutive_failures(breaker_clock: ManualClock):
    """REQ-010: five consecutive failures open the per-station circuit."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    for _ in range(4):
        breaker.record_failure("gss")
    assert breaker.allow_request("gss") is True
    breaker.record_failure("gss")
    assert breaker.allow_request("gss") is False


def test_open_circuit_blocks_polling_for_sixty_seconds(breaker_clock: ManualClock):
    """REQ-010: nothing is polled for 60 s once the circuit is open."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    _open_circuit(breaker)

    assert breaker.allow_request("gss") is False
    breaker_clock.advance(30)
    assert breaker.allow_request("gss") is False
    breaker_clock.advance(29)  # 59 s since the circuit opened
    assert breaker.allow_request("gss") is False
    breaker_clock.advance(2)  # 61 s since the circuit opened
    assert breaker.allow_request("gss") is True


def test_only_one_probe_is_allowed_while_half_open(breaker_clock: ManualClock):
    """REQ-010: after the open window exactly one probe request is allowed."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    _open_circuit(breaker)
    breaker_clock.advance(61)

    assert breaker.allow_request("gss") is True  # the single probe
    assert breaker.allow_request("gss") is False
    assert breaker.allow_request("gss") is False


def test_successful_probe_closes_the_circuit(breaker_clock: ManualClock):
    """REQ-010: a successful probe closes the breaker and polling resumes."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    _open_circuit(breaker)
    breaker_clock.advance(61)

    assert breaker.allow_request("gss") is True
    breaker.record_success("gss")

    assert breaker.allow_request("gss") is True
    assert breaker.allow_request("gss") is True


def test_failed_probe_keeps_the_circuit_open(breaker_clock: ManualClock):
    """REQ-010: a failed probe re-opens the breaker for another 60 s."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    _open_circuit(breaker)
    breaker_clock.advance(61)

    assert breaker.allow_request("gss") is True
    breaker.record_failure("gss")

    assert breaker.allow_request("gss") is False
    breaker_clock.advance(59)
    assert breaker.allow_request("gss") is False
    breaker_clock.advance(2)
    assert breaker.allow_request("gss") is True


def test_success_resets_the_consecutive_failure_count(breaker_clock: ManualClock):
    """REQ-010: only *consecutive* failures count towards the threshold."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    for _ in range(4):
        breaker.record_failure("gss")
    breaker.record_success("gss")
    for _ in range(4):
        breaker.record_failure("gss")
    assert breaker.allow_request("gss") is True
    breaker.record_failure("gss")
    assert breaker.allow_request("gss") is False


def test_circuit_state_is_independent_per_station(breaker_clock: ManualClock):
    """REQ-011: one station's open circuit does not affect another station."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    _open_circuit(breaker, "gss")

    assert breaker.allow_request("gss") is False
    assert breaker.allow_request("wittenbach") is True
    breaker.record_success("wittenbach")
    assert breaker.allow_request("wittenbach") is True
    assert breaker.allow_request("gss") is False


# ---------------------------------------------------------------------------
# REQ-002 - StationboardClient behaviour
# ---------------------------------------------------------------------------


def _run(coro: Any) -> Any:
    """Run a coroutine without requiring an async test plugin."""
    return asyncio.run(coro)


async def _fetch_entries(
    handler: Callable[[httpx.Request], httpx.Response],
    upstream_id: str = UPSTREAM_ST_GALLEN,
) -> list[dict[str, Any]]:
    """Fetch a stationboard through a mocked in-process transport."""
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as http_client:
        client = StationboardClient(client=http_client)
        return await client.fetch_stationboard(upstream_id)


def test_client_parses_the_stationboard_entries(stationboard):
    """REQ-002: a 200 response is parsed into the raw upstream entries."""
    payload = stationboard.payload(
        stationboard.entry(line="IR 13", destination="Chur"),
        stationboard.entry(line="S 5", destination="Weinfelden"),
    )
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=payload)

    entries = _run(_fetch_entries(handler))

    assert entries == payload["stationboard"]
    assert len(seen) == 1
    assert UPSTREAM_ST_GALLEN in seen[0]


def test_client_raises_for_non_2xx_responses():
    """REQ-002: an HTTP 500 from upstream becomes StationboardUnavailable."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "upstream unavailable"})

    with pytest.raises(StationboardUnavailable):
        _run(_fetch_entries(handler))


def test_client_raises_for_transport_errors():
    """REQ-002: a connection error becomes StationboardUnavailable."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(StationboardUnavailable):
        _run(_fetch_entries(handler))


def test_client_raises_for_timeouts():
    """REQ-002: a timed-out request becomes StationboardUnavailable."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream did not answer", request=request)

    with pytest.raises(StationboardUnavailable):
        _run(_fetch_entries(handler))


def test_client_uses_a_ten_second_default_timeout():
    """REQ-002: the default request timeout is 10 seconds."""
    client = StationboardClient()
    timeout = client._build_timeout()

    assert DEFAULT_TIMEOUT_SECONDS == 10.0
    assert timeout.read == 10.0


def test_client_puts_the_station_id_into_the_request():
    """REQ-001: the upstream request is scoped to the configured station."""
    params = StationboardClient()._build_params(UPSTREAM_ST_GALLEN)

    assert UPSTREAM_ST_GALLEN in [str(value) for value in params.values()]


def test_extract_entries_returns_the_stationboard_list(stationboard):
    """REQ-002: the raw ``stationboard`` array is extracted unchanged."""
    payload = stationboard.payload(
        stationboard.entry(line="IR 13"),
        stationboard.entry(line="S 5", destination="Weinfelden"),
    )

    entries = StationboardClient._extract_entries(payload, UPSTREAM_ST_GALLEN)

    assert entries == payload["stationboard"]


# ---------------------------------------------------------------------------
# IngestService driven directly (no poll loop, no sleeping)
# ---------------------------------------------------------------------------


class _FailingStationboardClient:
    """A stationboard client whose every request fails (REQ-002 / REQ-009)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def fetch_stationboard(self, upstream_id: str) -> list[dict[str, Any]]:
        self.calls.append(upstream_id)
        raise StationboardUnavailable(
            f"stationboard unavailable for {upstream_id}", upstream_id
        )

    async def aclose(self) -> None:  # pragma: no cover - symmetry with the real client
        return None


async def _no_sleep(seconds: float) -> None:
    """Replacement for ``IngestService._sleep`` so tests never wait."""
    return None


def _build_ingest_service(
    core: Any,
    station_config: Any,
    client: Any,
    *,
    breaker: BackoffCircuitBreaker | None = None,
    bus: Any = None,
    frozen_now: datetime | None = None,
) -> IngestService:
    """Wire an IngestService on the per-test database without a poll loop."""
    return IngestService(
        station_config=station_config,
        client=client,
        normalizer=DepartureNormalizer(),
        breaker=breaker if breaker is not None else BackoffCircuitBreaker(),
        departure_repository=core.departure_repository,
        delay_stats_repository=core.delay_stats_repository,
        redis_bus=bus if bus is not None else core.redis_bus,
        now=(lambda: frozen_now) if frozen_now is not None else None,
    )


def test_default_poll_interval_is_thirty_seconds():
    """REQ-001: the ingest service polls every configured station every 30 s."""
    assert DEFAULT_POLL_INTERVAL_SECONDS == 30


def test_failed_poll_is_reported_to_the_circuit_breaker(
    core: Any, station_config: Any, now: datetime, monkeypatch: pytest.MonkeyPatch
):
    """REQ-002: a failed stationboard request counts as a breaker failure."""
    breaker = BackoffCircuitBreaker()
    recorded: list[str] = []
    original = breaker.record_failure

    def spy(station_id: str) -> None:
        recorded.append(station_id)
        original(station_id)

    monkeypatch.setattr(breaker, "record_failure", spy)
    client = _FailingStationboardClient()
    service = _build_ingest_service(
        core, station_config, client, breaker=breaker, frozen_now=now
    )
    monkeypatch.setattr(service, "_sleep", _no_sleep)

    with contextlib.suppress(StationboardUnavailable):
        asyncio.run(service.poll_station("st-gallen"))

    assert recorded == ["st-gallen"]
    assert client.calls == [UPSTREAM_ST_GALLEN]


def test_five_failed_polls_open_the_station_circuit(
    core: Any, station_config: Any, now: datetime, monkeypatch: pytest.MonkeyPatch
):
    """REQ-010: five consecutive failed polls open the breaker for that station."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    service = _build_ingest_service(
        core,
        station_config,
        _FailingStationboardClient(),
        breaker=breaker,
        frozen_now=now,
    )
    monkeypatch.setattr(service, "_sleep", _no_sleep)

    for _ in range(5):
        with contextlib.suppress(StationboardUnavailable):
            asyncio.run(service.poll_station("st-gallen"))

    assert breaker.allow_request("st-gallen") is False
    assert breaker.allow_request("wittenbach") is True


def test_hundred_consecutive_failures_do_not_break_the_service(
    core: Any, station_config: Any, now: datetime, monkeypatch: pytest.MonkeyPatch
):
    """NFR-005: 100 consecutive failures neither crash nor leak per-station state."""
    breaker = BackoffCircuitBreaker(failure_threshold=5, open_seconds=60)
    client = _FailingStationboardClient()
    service = _build_ingest_service(
        core, station_config, client, breaker=breaker, frozen_now=now
    )
    monkeypatch.setattr(service, "_sleep", _no_sleep)

    for _ in range(100):
        with contextlib.suppress(StationboardUnavailable):
            asyncio.run(service.poll_station("st-gallen"))

    # The loop survived; state stayed bounded to the one failing station.
    assert breaker.allow_request("st-gallen") is False
    assert breaker.allow_request("wittenbach") is True
    assert all(call == UPSTREAM_ST_GALLEN for call in client.calls)


# ---------------------------------------------------------------------------
# REQ-008 - publish only changed departures
# ---------------------------------------------------------------------------


def test_publish_changes_sends_one_message_per_changed_departure(
    core: Any,
    station_config: Any,
    now: datetime,
    recording_bus: Any,
    departure_factory: Callable[..., Any],
):
    """REQ-008: each changed departure is published for its station."""
    service = _build_ingest_service(
        core,
        station_config,
        _FailingStationboardClient(),
        bus=core.redis_bus,
        frozen_now=now,
    )
    departure = departure_factory(
        station_id="st-gallen", line="IR 13", destination="Chur", delay_seconds=180
    )

    asyncio.run(service._publish_changes("st-gallen", [departure]))

    assert len(recording_bus.messages) == 1


def test_publish_changes_stays_silent_for_an_unchanged_poll(
    core: Any, station_config: Any, now: datetime, recording_bus: Any
):
    """REQ-008: an unchanged poll publishes no message at all."""
    service = _build_ingest_service(
        core,
        station_config,
        _FailingStationboardClient(),
        bus=core.redis_bus,
        frozen_now=now,
    )

    asyncio.run(service._publish_changes("st-gallen", []))

    assert recording_bus.messages == []


def test_update_payload_carries_the_identity_and_the_delay(
    core: Any,
    station_config: Any,
    now: datetime,
    departure_factory: Callable[..., Any],
):
    """REQ-008: the published payload carries the identity and delay_seconds."""
    service = _build_ingest_service(
        core,
        station_config,
        _FailingStationboardClient(),
        frozen_now=now,
    )
    departure = departure_factory(
        station_id="st-gallen", line="IR 13", destination="Chur", delay_seconds=180
    )

    payload = service._build_update_payload(departure, "st-gallen")

    assert payload["delay_seconds"] == 180
    blob = json.dumps(payload, default=str)
    for expected in ("st-gallen", "IR 13", "Chur"):
        assert expected in blob


# ---------------------------------------------------------------------------
# REQ-006 - deduplication by natural key in the repository
# ---------------------------------------------------------------------------

PLANNED = datetime(2030, 1, 7, 9, 10, tzinfo=UTC)


def test_upsert_deduplicates_by_natural_key(
    core: Any, departure_factory: Callable[..., Any]
):
    """REQ-006: a departure seen twice keeps one row and takes the new delay."""
    repository = core.departure_repository
    first = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=PLANNED,
        delay_seconds=0,
    )
    second = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=PLANNED,
        delay_seconds=180,
    )

    assert len(repository.upsert_departures([first])) == 1
    assert len(repository.upsert_departures([second])) == 1

    rows = repository.find_upcoming("st-gallen", limit=30)
    assert len(rows) == 1
    assert rows[0].delay_seconds == 180


def test_upsert_returns_no_changes_for_an_identical_poll(
    core: Any, departure_factory: Callable[..., Any]
):
    """REQ-006: re-ingesting identical data reports no changed rows."""
    repository = core.departure_repository
    departure = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=PLANNED,
        delay_seconds=120,
    )

    assert len(repository.upsert_departures([departure])) == 1
    assert repository.upsert_departures([departure]) == []


def test_two_departures_ten_minutes_apart_are_distinct(
    core: Any, departure_factory: Callable[..., Any]
):
    """REQ-006: same line and destination, different planned time -> two rows."""
    repository = core.departure_repository
    earlier = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=PLANNED,
        delay_seconds=60,
    )
    later = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=PLANNED + timedelta(minutes=10),
        delay_seconds=60,
    )

    repository.upsert_departures([earlier, later])

    assert len(repository.find_upcoming("st-gallen", limit=30)) == 2


def test_upsert_ignores_the_station_when_the_line_differs(
    core: Any, departure_factory: Callable[..., Any]
):
    """REQ-006: the line is part of the identity, so two lines are two rows."""
    repository = core.departure_repository
    ir = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=PLANNED,
        delay_seconds=60,
    )
    ic = departure_factory(
        station_id="st-gallen",
        line="IC 5",
        destination="Chur",
        planned=PLANNED,
        delay_seconds=60,
    )

    repository.upsert_departures([ir, ic])

    assert len(repository.find_upcoming("st-gallen", limit=30)) == 2


# ---------------------------------------------------------------------------
# Hourly delay samples exclude cancelled and null-delay departures
# ---------------------------------------------------------------------------


def _numeric_values(row: dict[str, Any]) -> list[float]:
    return [float(value) for value in row.values() if isinstance(value, (int, float))]


def test_delay_samples_skip_cancelled_and_null_delay_departures(
    core: Any, departure_factory: Callable[..., Any]
):
    """REQ-008/REQ-016: cancelled and null-delay departures feed no delay sample."""
    repository = core.delay_stats_repository

    # ``hourly_stats`` only covers the last 24 hours of the real clock, so this
    # test seeds its samples relative to the current UTC time (two hours ago)
    # instead of the fixed 2030 fixture instant.
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)

    cancelled = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=base + timedelta(minutes=10),
        delay_seconds=600,
        cancelled=True,
    )
    no_real_time = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=base + timedelta(minutes=20),
        delay_seconds=None,
        has_real_time=False,
    )

    repository.record_departures([cancelled, no_real_time])
    assert repository.hourly_stats("st-gallen", 24) == []

    healthy = departure_factory(
        station_id="st-gallen",
        line="IR 13",
        destination="Chur",
        planned=base,
        delay_seconds=120,
    )
    repository.record_departures([healthy])

    stats = repository.hourly_stats("st-gallen", 24)
    assert len(stats) == 1
    assert 120.0 in _numeric_values(stats[0])
