"""Shared fixtures for the OstschweizLive test suite.

Traces to REQ-013, REQ-027, REQ-030 and NFR-006.

Design rules
------------
* Every test gets its own SQLite database file below ``tmp_path``; tests never
  share state and never depend on execution order.
* The API and the ingest app are always built through the public factories
  (``create_app`` / ``create_ingest_app``), never assembled by hand.
* ``redis_url=""`` selects the in-process bus, so no Redis server is required.
* An autouse fixture rejects every non-loopback socket connection: the suite
  runs completely offline and finishes in far less than five minutes
  (NFR-006).
* All timestamps used for data are fixed in the future (2030) so nothing
  depends on the wall clock, except the two fixtures that exist precisely to
  test the 90 second staleness rule.
* The mounted station configuration uses the canonical station ids the rest of
  the suite addresses (``st-gallen``, ``wil-sg``, ``rorschach``, ``buchs-sg``,
  ``heerbrugg``); the optional sixth station from REQ-027 is ``gossau-sg``
  ("Gossau SG").
"""

from __future__ import annotations

import copy
import json
import random
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

import httpx
import pytest
from fastapi.testclient import TestClient

from ostschweiz_live.app import create_app
from ostschweiz_live.domain.models import Departure, Station
from ostschweiz_live.domain.station_config import StationConfig
from ostschweiz_live.ingest_app import create_ingest_app
from ostschweiz_live.wiring import build_core

# ---------------------------------------------------------------------------
# Constants shared with the tests
# ---------------------------------------------------------------------------

UTC = timezone.utc
CET = timezone(timedelta(hours=1))   # winter time in Switzerland
CEST = timezone(timedelta(hours=2))  # summer time in Switzerland

#: Frozen "now" for every deterministic fixture (2030-01-07 is a Monday).
FIXED_NOW = datetime(2030, 1, 7, 8, 0, tzinfo=UTC)

BOARD_LIMIT = 30
STALE_AFTER_SECONDS = 90

RECORDED_FIXTURE_NAME = "stgallen_2025-03-04.json"

#: The five default stations around St. Gallen (REQ-013 / REQ-027 / REQ-021).
DEFAULT_STATION_ENTRIES: tuple[dict[str, str], ...] = (
    {"id": "st-gallen", "name": "St. Gallen", "upstream_id": "8506302"},
    {"id": "wil-sg", "name": "Wil SG", "upstream_id": "8506200"},
    {"id": "rorschach", "name": "Rorschach", "upstream_id": "8506311"},
    {"id": "buchs-sg", "name": "Buchs SG", "upstream_id": "8506321"},
    {"id": "heerbrugg", "name": "Heerbrugg", "upstream_id": "8506324"},
)

#: The "Gossau SG" station from REQ-027: it is *not* one of the five defaults,
#: adding it to the mounted configuration file yields the six-station list.
#: ``GOSSAU_ENTRY`` points at the very same entry so tests that talk about
#: "Gossau SG" refer to the station added by the configuration change.
GOSSAU_ENTRY: dict[str, str] = {
    "id": "gossau-sg",
    "name": "Gossau SG",
    "upstream_id": "8506215",
}

#: Extra station used only by the six-station configuration fixture.
#: It must not collide with any of the :data:`DEFAULT_STATION_ENTRIES` ids.
EXTRA_STATION_ENTRY: dict[str, str] = GOSSAU_ENTRY

#: The station used by most seeded departures (it is part of the default five).
PRIMARY_STATION_ID = "st-gallen"
PRIMARY_STATION_UPSTREAM_ID = "8506302"


# ---------------------------------------------------------------------------
# Small helpers (module level so they can be reused by every test module)
# ---------------------------------------------------------------------------


def as_utc(moment: datetime | str) -> datetime:
    """Return ``moment`` as a timezone aware UTC datetime."""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _parse_moment(value: datetime | str) -> datetime:
    """Parse ``value`` into a timezone aware datetime, preserving its offset.

    Strings are parsed with :meth:`datetime.fromisoformat` and naive datetimes
    are interpreted as UTC.  Aware datetimes keep their original offset so the
    upstream payload serialized by :func:`to_api_timestamp` reflects a real
    ``+0100``/``+0200`` value (REQ-003).
    """
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def to_api_timestamp(moment: datetime) -> str:
    """Serialize like the upstream API does, e.g. ``2030-01-07T09:10:00+0100``."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S%z")


def write_station_config(path: Path, entries: Sequence[dict[str, str]]) -> Path:
    """Write a station configuration file (REQ-027) and return its path."""
    payload = {"stations": [dict(entry) for entry in entries]}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _optional_callable(obj: Any, names: Sequence[str]) -> Callable[..., Any] | None:
    """Return the first attribute of ``obj`` that exists and is callable."""
    for name in names:
        candidate = getattr(obj, name, None)
        if callable(candidate):
            return candidate
    return None


def _require_callable(obj: Any, names: Sequence[str]) -> Callable[..., Any]:
    method = _optional_callable(obj, names)
    if method is None:
        raise AttributeError(
            f"{type(obj).__name__} exposes none of the expected methods {list(names)!r}"
        )
    return method


# Candidate method names are listed because the persistence layer is allowed to
# name its write entry points; the first match wins.
_DEPARTURE_BULK_WRITERS = (
    "upsert_many",
    "upsert_departures",
    "save_many",
    "record_many",
    "store_many",
    "upsert_all",
)
_DEPARTURE_SINGLE_WRITERS = (
    "upsert",
    "upsert_departure",
    "save",
    "record",
    "store",
    "persist",
)
_DELAY_SAMPLE_WRITERS = (
    "record_sample",
    "upsert_sample",
    "record_departure",
    "add_sample",
    "save_sample",
    "record",
    "upsert",
)


# ---------------------------------------------------------------------------
# NFR-006: the suite must run without internet access
# ---------------------------------------------------------------------------

_ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", ""}


def _is_local_address(address: Any) -> bool:
    if isinstance(address, (str, bytes)):
        return True  # unix domain socket
    if isinstance(address, tuple) and address:
        host = address[0]
        if isinstance(host, bytes):
            host = host.decode(errors="ignore")
        return str(host) in _ALLOWED_HOSTS
    return False


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """NFR-006: make any outbound TCP connection fail immediately."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create_connection = socket.create_connection

    def _forbid(address: Any) -> RuntimeError:
        return RuntimeError(
            f"NFR-006: outbound network access to {address!r} is forbidden in tests"
        )

    def guarded_connect(self, address, *args, **kwargs):  # type: ignore[no-untyped-def]
        if _is_local_address(address):
            return real_connect(self, address, *args, **kwargs)
        raise _forbid(address)

    def guarded_connect_ex(self, address, *args, **kwargs):  # type: ignore[no-untyped-def]
        if _is_local_address(address):
            return real_connect_ex(self, address, *args, **kwargs)
        raise _forbid(address)

    def guarded_create_connection(address, *args, **kwargs):  # type: ignore[no-untyped-def]
        if _is_local_address(address):
            return real_create_connection(address, *args, **kwargs)
        raise _forbid(address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield


# ---------------------------------------------------------------------------
# Clock and randomness (deterministic by construction)
# ---------------------------------------------------------------------------


class FakeClock:
    """A manually advanced clock so no test has to sleep."""

    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self._now = as_utc(now)

    def now(self) -> datetime:
        return self._now

    def __call__(self) -> datetime:
        return self._now

    def set(self, moment: datetime) -> datetime:
        self._now = as_utc(moment)
        return self._now

    def advance(self, seconds: float = 0.0, **kwargs: float) -> datetime:
        delta = timedelta(seconds=seconds, **kwargs)
        self._now = self._now + delta
        return self._now

    def tick(self, seconds: float = 0.0) -> datetime:
        return self.advance(seconds)


@pytest.fixture
def now() -> datetime:
    """A fixed, future, UTC reference instant."""
    return FIXED_NOW


@pytest.fixture
def fake_clock() -> FakeClock:
    """A fake clock starting at :data:`FIXED_NOW`."""
    return FakeClock(FIXED_NOW)


@pytest.fixture
def seeded_random() -> random.Random:
    """A deterministically seeded random source for jitter/backoff tests."""
    return random.Random(20300107)


@pytest.fixture
def utc() -> Callable[..., datetime]:
    """Convenience builder for UTC datetimes used in seeds."""
    def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0,
             second: int = 0) -> datetime:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC)

    return _utc


# ---------------------------------------------------------------------------
# Station configuration files (REQ-013, REQ-027)
# ---------------------------------------------------------------------------


@pytest.fixture
def station_entries() -> list[dict[str, str]]:
    """A mutable copy of the five default station entries."""
    return copy.deepcopy(list(DEFAULT_STATION_ENTRIES))


@pytest.fixture
def five_station_config(tmp_path: Path, station_entries: list[dict[str, str]]) -> Path:
    """REQ-013: a mounted configuration file with exactly five stations."""
    return write_station_config(tmp_path / "stations.json", station_entries)


@pytest.fixture
def six_station_config(
    tmp_path: Path, station_entries: list[dict[str, str]]
) -> Path:
    """REQ-027: the five defaults plus a genuinely new sixth station.

    The added station is "Gossau SG" (``gossau-sg``), which is not part of the
    default five, so the mounted configuration change is a real code-free
    addition.
    """
    entries = copy.deepcopy(station_entries)
    extra = dict(EXTRA_STATION_ENTRY)
    existing_ids = {entry["id"] for entry in entries}
    if extra["id"] in existing_ids:  # pragma: no cover - defensive guard
        raise RuntimeError(
            f"EXTRA_STATION_ENTRY id {extra['id']!r} collides with a default station"
        )
    entries.append(extra)
    return write_station_config(tmp_path / "stations_six.json", entries)


@pytest.fixture
def zero_station_config(tmp_path: Path) -> Path:
    """REQ-013: a configuration file that explicitly configures no station."""
    return write_station_config(tmp_path / "stations_empty.json", [])


@pytest.fixture
def station_config(five_station_config: Path) -> StationConfig:
    """The loaded five-station configuration."""
    return StationConfig(path=str(five_station_config))


@pytest.fixture
def stations(station_config: StationConfig) -> list[Station]:
    """The five configured :class:`Station` value objects."""
    return station_config.list_stations()


# ---------------------------------------------------------------------------
# Application wiring
# ---------------------------------------------------------------------------


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    """An isolated SQLite database URL, unique per test."""
    return f"sqlite:///{tmp_path / 'ostschweiz_live.db'}"


@pytest.fixture
def core(database_url: str, five_station_config: Path) -> Iterator[Any]:
    """Fully wired :class:`CoreComponents` on the per-test SQLite database."""
    components = build_core(database_url, str(five_station_config), "")
    try:
        yield components
    finally:
        components.close()


@pytest.fixture
def api_app(database_url: str, five_station_config: Path):
    """The read-only API app (REQ-013) with the in-process bus, no Redis."""
    return create_app(
        database_url=database_url,
        station_config_path=str(five_station_config),
        redis_url="",
    )


@pytest.fixture
def client(api_app) -> Iterator[TestClient]:
    """HTTP test client for the API app (lifespan entered)."""
    with TestClient(api_app) as test_client:
        yield test_client


@pytest.fixture
def client_factory(database_url: str) -> Iterator[Callable[..., TestClient]]:
    """Build additional API clients, e.g. with the six- or zero-station config."""
    created: list[TestClient] = []

    def _make(config_path: Path | str | None = None, **kwargs: Any) -> TestClient:
        app = create_app(
            database_url=database_url,
            station_config_path=str(config_path) if config_path is not None else None,
            redis_url="",
            **kwargs,
        )
        test_client = TestClient(app)
        test_client.__enter__()
        created.append(test_client)
        return test_client

    try:
        yield _make
    finally:
        for test_client in reversed(created):
            test_client.__exit__(None, None, None)


@pytest.fixture
def ingest_app(database_url: str, five_station_config: Path):
    """The ingest container app; its poll loop is only started by lifespan."""
    return create_ingest_app(
        database_url=database_url,
        station_config_path=str(five_station_config),
        redis_url="",
    )


@pytest.fixture
def ingest_client(ingest_app) -> Iterator[TestClient]:
    """Client for the ingest app's ``/health`` without starting the poll loop.

    The context manager is deliberately *not* entered: entering it would run
    ``IngestService.run()`` and hammer the (blocked) upstream API in the
    background. Tests that need the loop drive ``IngestService`` directly.
    """
    test_client = TestClient(ingest_app)
    try:
        yield test_client
    finally:
        # The context manager was never entered; only ``close`` is needed.
        test_client.close()


@pytest.fixture
def ws_connect(client: TestClient) -> Callable[[str], Any]:
    """Open a websocket to ``/ws/stations/{id}`` as a context manager."""
    def _connect(station_id: str):
        return client.websocket_connect(f"/ws/stations/{station_id}")

    return _connect


# ---------------------------------------------------------------------------
# Departure and delay-sample seed factories
# ---------------------------------------------------------------------------


@pytest.fixture
def departure_factory() -> Callable[..., Departure]:
    """Build valid :class:`Departure` rows with sensible, deterministic defaults."""

    def _make(
        *,
        station_id: str = PRIMARY_STATION_ID,
        line: str = "IR 13",
        destination: str = "Chur",
        planned: datetime | str | None = None,
        expected: datetime | str | None = None,
        delay_seconds: int | None = None,
        has_real_time: bool | None = None,
        cancelled: bool = False,
        departure_id: str | None = None,
        last_success_at: datetime | str | None = None,
    ) -> Departure:
        planned_dt = (
            as_utc(planned) if planned is not None else FIXED_NOW + timedelta(minutes=10)
        )
        expected_dt = as_utc(expected) if expected is not None else None
        if expected_dt is None and delay_seconds is not None:
            expected_dt = planned_dt + timedelta(seconds=delay_seconds)
        if delay_seconds is None and expected_dt is not None:
            delay_seconds = int((expected_dt - planned_dt).total_seconds())
        if has_real_time is None:
            has_real_time = expected_dt is not None
        identifier = departure_id or (
            f"{station_id}:{line}:{destination}:{planned_dt.isoformat()}"
        )
        return Departure(
            departure_id=identifier,
            station_id=station_id,
            line=line,
            destination=destination,
            planned_departure=planned_dt,
            expected_departure=expected_dt,
            delay_seconds=delay_seconds,
            has_real_time=has_real_time,
            cancelled=cancelled,
            last_success_at=as_utc(last_success_at) if last_success_at is not None else None,
        )

    return _make


@pytest.fixture
def departure_series(departure_factory: Callable[..., Departure]) -> Callable[..., list[Departure]]:
    """Build ``count`` departures of one station, ``step_minutes`` apart."""

    def _make(
        count: int = 5,
        *,
        station_id: str = PRIMARY_STATION_ID,
        line: str = "IR 13",
        destination: str = "Chur",
        start: datetime | None = None,
        step_minutes: int = 5,
        delay_seconds: int | None = None,
    ) -> list[Departure]:
        base = as_utc(start) if start is not None else FIXED_NOW + timedelta(minutes=5)
        return [
            departure_factory(
                station_id=station_id,
                line=line,
                destination=destination,
                planned=base + timedelta(minutes=step_minutes * index),
                delay_seconds=delay_seconds,
            )
            for index in range(count)
        ]

    return _make


@pytest.fixture
def delay_sample_factory(departure_factory: Callable[..., Departure]) -> Callable[..., Departure]:
    """Build departures whose delay feeds the hourly statistics (REQ-016)."""

    def _make(
        *,
        station_id: str = PRIMARY_STATION_ID,
        line: str = "IR 13",
        destination: str = "Chur",
        delay_seconds: int | None = 120,
        planned: datetime | str | None = None,
        cancelled: bool = False,
    ) -> Departure:
        return departure_factory(
            station_id=station_id,
            line=line,
            destination=destination,
            planned=planned,
            delay_seconds=delay_seconds,
            has_real_time=delay_seconds is not None,
            cancelled=cancelled,
        )

    return _make


@pytest.fixture
def seed_departures(core: Any) -> Callable[[Iterable[Departure]], Any]:
    """Persist departures through the real repository (idempotent upsert)."""
    repository = core.departure_repository

    def _seed(departures: Iterable[Departure]) -> Any:
        rows = list(departures)
        if not rows:
            return []
        bulk = _optional_callable(repository, _DEPARTURE_BULK_WRITERS)
        if bulk is not None:
            return bulk(rows)
        single = _require_callable(repository, _DEPARTURE_SINGLE_WRITERS)
        return [single(row) for row in rows]

    return _seed


@pytest.fixture
def seed_delay_sample(core: Any) -> Callable[[Departure], Any]:
    """Record one delay sample for a departure."""
    repository = core.delay_stats_repository
    writer = _require_callable(repository, _DELAY_SAMPLE_WRITERS)

    def _seed(departure: Departure) -> Any:
        return writer(departure)

    return _seed


@pytest.fixture
def seed_delay_samples(seed_delay_sample: Callable[[Departure], Any]) -> Callable[[Iterable[Departure]], list[Any]]:
    """Record one delay sample per departure."""

    def _seed(departures: Iterable[Departure]) -> list[Any]:
        return [seed_delay_sample(departure) for departure in departures]

    return _seed


@pytest.fixture
def last_success_fresh() -> datetime:
    """A ``last_success_at`` well inside the 90 second staleness window."""
    return datetime.now(UTC) - timedelta(seconds=5)


@pytest.fixture
def last_success_stale() -> datetime:
    """A ``last_success_at`` well outside the 90 second staleness window."""
    return datetime.now(UTC) - timedelta(seconds=STALE_AFTER_SECONDS * 3)


# ---------------------------------------------------------------------------
# Raw upstream stationboard payload builders
# ---------------------------------------------------------------------------


def _category_of(line: str) -> str:
    return line.split(" ", 1)[0] if line else ""


def _number_of(line: str) -> str:
    parts = line.split(" ", 1)
    return parts[1] if len(parts) == 2 else ""


class StationboardBuilder:
    """Builds raw ``transport.opendata.ch`` stationboard payloads.

    The shape mirrors the real API: an entry has ``name``/``category``/
    ``number``/``operator``/``to`` and a ``stop`` object carrying the planned
    ``departure`` (with a numeric UTC offset, e.g. ``+0100``) and, when real
    time data is available, a ``prognosis`` with the expected departure.

    The original ``planned`` / ``prognosis`` datetime offset is preserved when
    serializing the upstream ``departure`` strings (REQ-003); ``as_utc`` is
    only used to compute the numeric delay in seconds.
    """

    def __init__(
        self,
        station_id: str = PRIMARY_STATION_UPSTREAM_ID,
        station_name: str = "St. Gallen",
    ) -> None:
        self.station_id = station_id
        self.station_name = station_name

    # -- entries ---------------------------------------------------------
    def entry(
        self,
        *,
        line: str = "IR 13",
        destination: str = "Chur",
        planned: datetime | str | None = None,
        prognosis: datetime | str | None = None,
        cancelled: bool = False,
        platform: str = "3",
        operator: str = "SOB",
        category: str | None = None,
        number: str | None = None,
    ) -> dict[str, Any]:
        if planned is None:
            planned_dt = FIXED_NOW + timedelta(minutes=10)
        else:
            planned_dt = _parse_moment(planned)
        stop: dict[str, Any] = {
            "station": {"id": self.station_id, "name": self.station_name},
            "departure": to_api_timestamp(planned_dt),
            "platform": platform,
        }
        entry: dict[str, Any] = {
            "name": line,
            "category": category if category is not None else _category_of(line),
            "number": number if number is not None else _number_of(line),
            "operator": operator,
            "to": destination,
            "stop": stop,
        }
        if prognosis is not None:
            expected_dt = _parse_moment(prognosis)
            delay = int((as_utc(expected_dt) - as_utc(planned_dt)).total_seconds())
            stop["delay"] = delay
            stop["prognosis"] = {
                "departure": to_api_timestamp(expected_dt),
                "delay": delay,
                "platform": platform,
            }
        if cancelled:
            # The flag is mirrored on the entry and on the stop so the
            # normalizer can pick it up from either upstream shape.
            entry["cancelled"] = True
            stop["cancelled"] = True
        return entry

    def payload(
        self,
        *entries: dict[str, Any],
        station_id: str | None = None,
        station_name: str | None = None,
    ) -> dict[str, Any]:
        return {
            "station": {
                "id": station_id or self.station_id,
                "name": station_name or self.station_name,
            },
            "stationboard": [dict(entry) for entry in entries],
        }

    def single(self, **kwargs: Any) -> dict[str, Any]:
        return self.payload(self.entry(**kwargs))

    # -- named scenarios -------------------------------------------------
    def cet(self, **kwargs: Any) -> dict[str, Any]:
        """A winter-time (CET, UTC+1) departure."""
        kwargs.setdefault("planned", datetime(2030, 1, 7, 9, 10, tzinfo=CET))
        return self.entry(**kwargs)

    def cest(self, **kwargs: Any) -> dict[str, Any]:
        """A summer-time (CEST, UTC+2) departure."""
        kwargs.setdefault("planned", datetime(2030, 7, 8, 9, 10, tzinfo=CEST))
        return self.entry(**kwargs)

    def without_prognosis(self, **kwargs: Any) -> dict[str, Any]:
        """A departure with a null/absent prognosis (no real time data)."""
        kwargs.pop("prognosis", None)
        return self.entry(**kwargs)

    def cancelled_entry(self, **kwargs: Any) -> dict[str, Any]:
        """A cancelled departure."""
        kwargs["cancelled"] = True
        return self.entry(**kwargs)


@pytest.fixture
def stationboard() -> StationboardBuilder:
    """Builder for raw upstream stationboard JSON (CET/CEST/null/cancelled)."""
    return StationboardBuilder()


@pytest.fixture
def stationboard_factory() -> Callable[..., StationboardBuilder]:
    """Build a payload builder for another upstream station."""
    def _make(
        station_id: str = PRIMARY_STATION_UPSTREAM_ID,
        station_name: str = "St. Gallen",
    ) -> StationboardBuilder:
        return StationboardBuilder(station_id, station_name)

    return _make


# ---------------------------------------------------------------------------
# Mocked upstream HTTP server (httpx.MockTransport) - no real network
# ---------------------------------------------------------------------------


class FakeUpstream:
    """Recorded-response double for the external stationboard API.

    Besides scripted payloads and status codes it can simulate a hanging
    upstream (:meth:`timeout`) so timeout handling and the circuit breaker can
    be exercised without any socket being opened.
    """

    def __init__(self, base_url: str = "https://transport.opendata.ch/v1") -> None:
        self.base_url = base_url
        self.requests: list[httpx.Request] = []
        self.payloads: dict[str, Any] = {}
        self.status_codes: dict[str, int] = {}
        self.timeouts: set[str] = set()
        self.default_payload: Any = {"station": {"id": "", "name": ""}, "stationboard": []}
        self.default_status_code = 200
        self.default_timeout = False

    # -- configuration ---------------------------------------------------
    def set_stationboard(self, station: str, payload: Any, status_code: int = 200) -> "FakeUpstream":
        self.payloads[station] = payload
        self.status_codes[station] = status_code
        self.timeouts.discard(station)
        return self

    def fail(self, station: str | None = None, status_code: int = 503) -> "FakeUpstream":
        if station is None:
            self.default_status_code = status_code
        else:
            self.status_codes[station] = status_code
        return self

    def timeout(self, station: str | None = None) -> "FakeUpstream":
        """Make requests for ``station`` (or all) raise a read timeout."""
        if station is None:
            self.default_timeout = True
        else:
            self.timeouts.add(station)
        return self

    def recover(self) -> "FakeUpstream":
        self.default_status_code = 200
        self.default_timeout = False
        self.timeouts.clear()
        self.status_codes = {key: 200 for key in self.status_codes}
        return self

    # -- transport -------------------------------------------------------
    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        station = (
            request.url.params.get("station")
            or request.url.params.get("id")
            or ""
        )
        if self.default_timeout or station in self.timeouts:
            raise httpx.ReadTimeout("simulated upstream timeout", request=request)
        status_code = self.status_codes.get(station, self.default_status_code)
        if status_code >= 400:
            return httpx.Response(status_code, json={"error": "upstream unavailable"})
        payload = self.payloads.get(station, self.default_payload)
        return httpx.Response(status_code, json=payload)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def async_client(self, base_url: str | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport, base_url=base_url or self.base_url
        )

    @property
    def requested_stations(self) -> list[str]:
        return [
            request.url.params.get("station") or request.url.params.get("id") or ""
            for request in self.requests
        ]


@pytest.fixture
def fake_upstream() -> FakeUpstream:
    """A scripted upstream served purely in-process through httpx.MockTransport."""
    return FakeUpstream()


@pytest.fixture
def mock_transport_factory() -> Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport]:
    """Wrap an arbitrary handler function into an ``httpx.MockTransport``."""
    def _build(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
        return httpx.MockTransport(handler)

    return _build


# ---------------------------------------------------------------------------
# Recorded fixture from production data (REQ-030)
# ---------------------------------------------------------------------------


def _find_recorded_fixture() -> Path | None:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "fixtures" / RECORDED_FIXTURE_NAME,
        here / "data" / RECORDED_FIXTURE_NAME,
        here / RECORDED_FIXTURE_NAME,
        here.parent / "fixtures" / RECORDED_FIXTURE_NAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    matches = sorted(here.rglob(RECORDED_FIXTURE_NAME))
    return matches[0] if matches else None


@pytest.fixture(scope="session")
def recorded_stationboard_path() -> Path:
    """Path of the recorded real stationboard response used by REQ-030."""
    path = _find_recorded_fixture()
    if path is None:
        pytest.skip(f"recorded fixture {RECORDED_FIXTURE_NAME!r} is not available")
    return path


@pytest.fixture(scope="session")
def recorded_stationboard(recorded_stationboard_path: Path) -> dict[str, Any]:
    """The parsed recorded stationboard response for St. Gallen."""
    return json.loads(recorded_stationboard_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# In-process bus that records everything that was published
# ---------------------------------------------------------------------------


class BusRecorder:
    """Wraps the real in-process :class:`RedisBus` and records every publish."""

    def __init__(self, bus: Any) -> None:
        self.bus = bus
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def install(self) -> "BusRecorder":
        for name in dir(type(self.bus)):
            if "publish" not in name.lower():
                continue
            attribute = getattr(self.bus, name, None)
            if not callable(attribute):
                continue
            setattr(self.bus, name, self._wrap(name, attribute))
        return self

    def _wrap(self, name: str, function: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            return function(*args, **kwargs)

        wrapper.__name__ = getattr(function, "__name__", name)
        wrapper.__doc__ = getattr(function, "__doc__", None)
        return wrapper

    # -- inspection ------------------------------------------------------
    @property
    def messages(self) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
        return list(self.calls)

    def clear(self) -> None:
        self.calls.clear()

    def payloads(self) -> list[Any]:
        """Every published value decoded from JSON where possible."""
        decoded: list[Any] = []
        for _name, args, kwargs in self.calls:
            for value in (*args, *kwargs.values()):
                if isinstance(value, (bytes, bytearray)):
                    value = value.decode("utf-8")
                if isinstance(value, str):
                    try:
                        decoded.append(json.loads(value))
                        continue
                    except (TypeError, ValueError):
                        pass
                if isinstance(value, (dict, list)):
                    decoded.append(value)
        return decoded

    def channels(self) -> list[str]:
        """Every channel name seen in a publish call, in order."""
        found: list[str] = []
        for _name, args, kwargs in self.calls:
            for value in (*args, *kwargs.values()):
                if isinstance(value, str) and value.startswith("station:"):
                    found.append(value)
        return found

    def channels_for(self, station_id: str) -> list[str]:
        return [channel for channel in self.channels() if station_id in channel]


@pytest.fixture
def recording_bus(core: Any) -> BusRecorder:
    """The wired in-process bus, recording every published message."""
    recorder = BusRecorder(core.redis_bus).install()
    return recorder


# ---------------------------------------------------------------------------
# pytest configuration
# ---------------------------------------------------------------------------


def pytest_configure(config: pytest.Config) -> None:
    """Register the suite's markers so `-m` selection works without warnings."""
    for marker, description in (
        ("unit", "fast, dependency-free unit test"),
        ("integration", "test against the wired stack with mocked upstream"),
        ("e2e", "end-to-end test over the public HTTP/WebSocket surface"),
        ("chaos", "fault-injection test for upstream failures (REQ-032)"),
        ("slow", "test that needs noticeably more than a second"),
    ):
        config.addinivalue_line("markers", f"{marker}: {description}")
