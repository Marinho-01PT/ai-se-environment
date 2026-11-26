"""Shared pytest fixtures for the calendar application test suite.

This module intentionally contains no tests.  It provides:

* temporary SQLite database paths and repository/service factories,
* a Flask application and test client wired to a temporary database,
* helpers for restarting the app against the same database file,
* payload factories for the event shapes used throughout the acceptance tests,
* small date-range and URL helpers.
"""

from __future__ import annotations

import inspect
from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import pytest

from calendar_app.app import build_api_server, create_app
from calendar_app.persistence.event_repository import EventRepository


# ---------------------------------------------------------------------------
# Plain helper functions
# ---------------------------------------------------------------------------


def iso_date(value: date) -> str:
    """Return an ISO 8601 date string (``YYYY-MM-DD``)."""
    return value.isoformat()


def iso_datetime(value: datetime) -> str:
    """Return an ISO 8601 local date-time string without timezone offset."""
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def month_bounds(year: int, month: int) -> tuple[date, date]:
    """Return the first and last date of *month* in *year*."""
    return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def week_bounds(day: date) -> tuple[date, date]:
    """Return the Monday and Sunday of the week containing *day*."""
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def _event_payload(
    title: str,
    start: str,
    end: str,
    *,
    all_day: bool = False,
    description: str = "",
    recurrence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the JSON payload for creating or updating an event."""
    return {
        "title": title,
        "start": start,
        "end": end,
        "all_day": all_day,
        "description": description,
        "recurrence": recurrence,
    }


def _make_event_service(repository: EventRepository) -> Any:
    """Construct an EventService around *repository*.

    The exact constructor signature is not part of the public interface used by
    the tests, so this helper inspects the class and tries the usual wiring
    shapes.  It keeps the fixtures usable even if the service accepts an
    optional recurrence strategy.
    """
    from calendar_app.services.event_service import EventService

    recurrence_service = None
    try:
        from calendar_app.services.recurrence_service import RecurrenceService

        recurrence_service = RecurrenceService()
    except Exception:  # pragma: no cover - defensive only
        recurrence_service = None

    try:
        parameters = inspect.signature(EventService).parameters
    except (TypeError, ValueError):  # pragma: no cover - defensive only
        parameters = {}

    kwargs: dict[str, Any] = {}
    for name, parameter in parameters.items():
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        lower = name.lower()
        if "recurrence" in lower:
            if recurrence_service is not None:
                kwargs[name] = recurrence_service
        elif "repo" in lower:
            kwargs[name] = repository

    if kwargs:
        try:
            return EventService(**kwargs)
        except TypeError:
            pass

    attempts: list[Callable[[], Any]] = []
    if recurrence_service is not None:
        attempts.extend(
            [
                lambda: EventService(repository, recurrence_service),
                lambda: EventService(
                    repository, recurrence_service=recurrence_service
                ),
                lambda: EventService(
                    repository=repository, recurrence_service=recurrence_service
                ),
                lambda: EventService(
                    event_repository=repository,
                    recurrence_service=recurrence_service,
                ),
            ]
        )
    attempts.extend(
        [
            lambda: EventService(repository),
            lambda: EventService(repository=repository),
            lambda: EventService(event_repository=repository),
        ]
    )

    last_error: Exception | None = None
    for attempt in attempts:
        try:
            return attempt()
        except TypeError as exc:  # pragma: no cover - depends on implementation
            last_error = exc

    raise RuntimeError("Unable to construct EventService") from last_error


# ---------------------------------------------------------------------------
# Database, repository, service and application fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> Path:
    """A temporary SQLite database file path for one test."""
    return tmp_path / "calendar-test.db"


@pytest.fixture
def db_path(tmp_db_path: Path) -> Path:
    """Alias for :func:`tmp_db_path`."""
    return tmp_db_path


@pytest.fixture
def repository(tmp_db_path: Path) -> EventRepository:
    """An initialized EventRepository backed by a temporary SQLite file."""
    repo = EventRepository(str(tmp_db_path))
    repo.init_schema()
    return repo


@pytest.fixture
def repo(repository: EventRepository) -> EventRepository:
    """Alias for :func:`repository`."""
    return repository


@pytest.fixture
def service(repository: EventRepository) -> Any:
    """An EventService wired to the temporary repository."""
    return _make_event_service(repository)


@pytest.fixture
def event_service(service: Any) -> Any:
    """Alias for :func:`service`."""
    return service


@pytest.fixture
def app_factory(tmp_db_path: Path) -> Callable[..., Any]:
    """Factory returning a Flask app for a given database path."""

    def factory(
        db_path: str | Path | None = None,
        **kwargs: Any,
    ) -> Any:
        application = create_app(db_path or tmp_db_path, **kwargs)
        application.config.update(TESTING=True)
        return application

    return factory


@pytest.fixture
def make_app(app_factory: Callable[..., Any]) -> Callable[..., Any]:
    """Alias for :func:`app_factory`."""
    return app_factory


@pytest.fixture
def app(app_factory: Callable[..., Any]) -> Any:
    """The Flask application under test, backed by a temporary database."""
    return app_factory()


@pytest.fixture
def client(app: Any) -> Any:
    """Flask test client for the application under test."""
    return app.test_client()


@pytest.fixture
def api_server(tmp_db_path: Path) -> Any:
    """An ApiServer wired to a temporary SQLite database."""
    return build_api_server(str(tmp_db_path))


@pytest.fixture
def server(api_server: Any) -> Any:
    """Alias for :func:`api_server`."""
    return api_server


@pytest.fixture
def restart_app(tmp_db_path: Path) -> Callable[[], Any]:
    """Return a callable that opens a fresh app against the same database."""

    def restart() -> Any:
        application = create_app(str(tmp_db_path))
        application.config.update(TESTING=True)
        return application

    return restart


@pytest.fixture
def restart_client(restart_app: Callable[[], Any]) -> Any:
    """A test client for a freshly restarted app using the same database."""
    return restart_app().test_client()


# ---------------------------------------------------------------------------
# Event payload factories
# ---------------------------------------------------------------------------


@pytest.fixture
def event_payload() -> Callable[..., dict[str, Any]]:
    """General event payload factory with sensible defaults."""

    def make(
        title: str = "Team Sync",
        start: str = "2025-03-10T10:00:00",
        end: str = "2025-03-10T11:00:00",
        **overrides: Any,
    ) -> dict[str, Any]:
        payload = _event_payload(title, start, end)
        payload.update(overrides)
        return payload

    return make


@pytest.fixture
def one_off_payload() -> Callable[..., dict[str, Any]]:
    """Factory for a valid one-off timed event payload."""

    def make(
        title: str = "Team Sync",
        start: str = "2025-03-10T10:00:00",
        end: str = "2025-03-10T11:00:00",
        description: str = "",
        **overrides: Any,
    ) -> dict[str, Any]:
        payload = _event_payload(
            title,
            start,
            end,
            description=description,
        )
        payload.update(overrides)
        return payload

    return make


@pytest.fixture
def all_day_payload() -> Callable[..., dict[str, Any]]:
    """Factory for a valid all-day event payload."""

    def make(
        title: str = "Holiday",
        day: str = "2025-03-10",
        description: str = "",
        **overrides: Any,
    ) -> dict[str, Any]:
        payload = _event_payload(
            title,
            day,
            day,
            all_day=True,
            description=description,
        )
        payload.update(overrides)
        return payload

    return make


@pytest.fixture
def weekly_until_payload() -> Callable[..., dict[str, Any]]:
    """Factory for a weekly recurring payload limited by an end date."""

    def make(
        title: str = "Team Sync",
        start: str = "2025-03-10T09:00:00",
        end: str = "2025-03-10T10:00:00",
        until_date: str = "2025-04-07",
        description: str = "",
        **overrides: Any,
    ) -> dict[str, Any]:
        recurrence: dict[str, Any] = {
            "frequency": "weekly",
            "until_date": until_date,
        }
        explicit_recurrence = overrides.pop("recurrence", None)
        if isinstance(explicit_recurrence, dict):
            recurrence.update(explicit_recurrence)

        payload = _event_payload(
            title,
            start,
            end,
            description=description,
            recurrence=recurrence,
        )
        payload.update(overrides)
        return payload

    return make


@pytest.fixture
def weekly_count_payload() -> Callable[..., dict[str, Any]]:
    """Factory for a weekly recurring payload limited by occurrence count."""

    def make(
        title: str = "Team Sync",
        start: str = "2025-03-10T09:00:00",
        end: str = "2025-03-10T10:00:00",
        count: int = 3,
        description: str = "",
        **overrides: Any,
    ) -> dict[str, Any]:
        recurrence: dict[str, Any] = {
            "frequency": "weekly",
            "count": count,
        }
        explicit_recurrence = overrides.pop("recurrence", None)
        if isinstance(explicit_recurrence, dict):
            recurrence.update(explicit_recurrence)

        payload = _event_payload(
            title,
            start,
            end,
            description=description,
            recurrence=recurrence,
        )
        payload.update(overrides)
        return payload

    return make


# ---------------------------------------------------------------------------
# Range, URL and query helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def month_range() -> Callable[[int, int], tuple[date, date]]:
    """Return a helper for inclusive month bounds."""
    return month_bounds


@pytest.fixture
def week_range() -> Callable[[date], tuple[date, date]]:
    """Return a helper for the Monday-Sunday bounds of a week."""
    return week_bounds


@pytest.fixture
def search_params() -> Callable[[str], dict[str, str]]:
    """Build query parameters for a title search."""

    def make(query: str) -> dict[str, str]:
        return {"q": query}

    return make


@pytest.fixture
def event_url() -> Callable[..., str]:
    """Build an event API URL."""

    def make(event_id: int, suffix: str = "") -> str:
        return f"/api/events/{event_id}{suffix}"

    return make
