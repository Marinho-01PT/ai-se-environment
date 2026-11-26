"""Unit tests for the EventService application layer.

The tests use the shared temporary SQLite repository fixtures and exercise the
service through its public interface only.  They cover validation, persistence,
scope-aware mutations of weekly series, range expansion, search ordering and the
batched exception lookup performed while expanding a range.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest

from calendar_app.domain.errors import NotFoundError, ValidationError
from calendar_app.services.event_service import EventService
from calendar_app.services.recurrence_service import RecurrenceService


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _event_id(event: Any) -> int:
    """Return the id of an Event returned by the service."""
    value = getattr(event, "id", None)
    if value is None:
        value = event.to_dict().get("id")
    assert value is not None, "created event should have an id"
    return int(value)


def _field(obj: Any, name: str) -> Any:
    """Read *name* from an object attribute or from its to_dict() output."""
    if hasattr(obj, name):
        return getattr(obj, name)
    data = obj.to_dict()
    if name in data:
        return data[name]
    raise AssertionError(f"{obj!r} has no field {name!r}")


def _as_iso(value: Any) -> str:
    if isinstance(value, str):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)
    if "T" in text:
        text = text.split("T", 1)[0]
    if " " in text:
        text = text.split(" ", 1)[0]
    return date.fromisoformat(text)


def _occurrence_date(occurrence: Any) -> date:
    for name in ("date", "occurrence_date", "start_date"):
        try:
            return _as_date(_field(occurrence, name))
        except AssertionError:
            continue
    return _as_date(_field(occurrence, "start"))


def _occurrence_title(occurrence: Any) -> str:
    return str(_field(occurrence, "title"))


def _single_scope(service: Any) -> str:
    """Pick the supported scope keyword for a single-occurrence mutation."""
    for candidate in (
        "occurrence",
        "single",
        "this",
        "this_occurrence",
        "single_occurrence",
    ):
        try:
            if service._is_single_scope(candidate):
                return candidate
        except Exception:
            pass
    return "occurrence"


def _sorted_occurrences(service: Any, start: date, end: date) -> list[Any]:
    return sorted(service.list_occurrences(start, end), key=_occurrence_date)


class _RepositorySpy:
    """Delegate to a real repository while recording method calls."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._inner, name)
        if not callable(attribute):
            return attribute

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            return attribute(*args, **kwargs)

        return wrapper


# ---------------------------------------------------------------------------
# Validation and creation
# ---------------------------------------------------------------------------


def test_create_rejects_empty_title_and_stores_no_event(service, event_payload):
    """REQ-002: an empty title is rejected and no event is stored."""
    with pytest.raises(ValidationError) as excinfo:
        service.create_event(event_payload(title=""))

    assert str(excinfo.value) == "Title is required"
    assert service.list_occurrences(date(2025, 3, 1), date(2025, 3, 31)) == []


def test_create_rejects_title_longer_than_120_characters(service, event_payload):
    """REQ-002: a title longer than 120 characters is rejected."""
    with pytest.raises(ValidationError) as excinfo:
        service.create_event(event_payload(title="x" * 121))

    assert str(excinfo.value) == "Title must be at most 120 characters"
    assert service.list_occurrences(date(2025, 3, 1), date(2025, 3, 31)) == []


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2025-03-10T11:00:00", "2025-03-10T10:00:00"),
        ("2025-03-10T10:00:00", "2025-03-10T10:00:00"),
    ],
)
def test_create_rejects_end_not_after_start(service, event_payload, start, end):
    """REQ-003: end must be strictly after start when creating an event."""
    with pytest.raises(ValidationError) as excinfo:
        service.create_event(event_payload(title="Bad range", start=start, end=end))

    assert str(excinfo.value) == "End must be after start"
    assert service.list_occurrences(date(2025, 3, 1), date(2025, 3, 31)) == []


def test_create_event_is_retrievable_with_its_fields(service, event_payload):
    """REQ-015: a created event is available through the service with its fields."""
    created = service.create_event(
        event_payload(title="Team Sync", description="Planning")
    )
    event_id = _event_id(created)

    loaded = service.get_event(event_id)
    assert _field(loaded, "title") == "Team Sync"
    assert _as_iso(_field(loaded, "start")).startswith("2025-03-10T10:00:00")
    assert _as_iso(_field(loaded, "end")).startswith("2025-03-10T11:00:00")
    assert _field(loaded, "description") == "Planning"
    assert bool(_field(loaded, "all_day")) is False


# ---------------------------------------------------------------------------
# Editing and deleting
# ---------------------------------------------------------------------------


def test_update_event_changes_title_and_persists(service, event_payload):
    """REQ-004: an existing event's title can be changed and saved."""
    created = service.create_event(event_payload(title="Team Sync"))
    event_id = _event_id(created)

    service.update_event(event_id, {"title": "Team Sync v2"})

    loaded = service.get_event(event_id)
    assert _field(loaded, "title") == "Team Sync v2"
    occurrences = _sorted_occurrences(service, date(2025, 3, 1), date(2025, 3, 31))
    assert [_occurrence_title(o) for o in occurrences] == ["Team Sync v2"]


def test_update_rejects_invalid_title_and_keeps_original(service, event_payload):
    """REQ-002, REQ-004: an invalid update is rejected without changing the event."""
    created = service.create_event(event_payload(title="Original"))
    event_id = _event_id(created)

    with pytest.raises(ValidationError) as excinfo:
        service.update_event(event_id, {"title": ""})

    assert str(excinfo.value) == "Title is required"
    assert _field(service.get_event(event_id), "title") == "Original"


def test_update_rejects_end_not_after_start_and_keeps_original(service, event_payload):
    """REQ-003, REQ-004: an invalid time range update leaves the event unchanged."""
    created = service.create_event(event_payload(title="Original"))
    event_id = _event_id(created)

    with pytest.raises(ValidationError) as excinfo:
        service.update_event(event_id, {"end": "2025-03-10T09:00:00"})

    assert str(excinfo.value) == "End must be after start"
    loaded = service.get_event(event_id)
    assert _as_iso(_field(loaded, "end")).startswith("2025-03-10T11:00:00")


def test_update_unknown_event_raises_not_found(service):
    """REQ-004: updating a missing event raises NotFoundError."""
    with pytest.raises(NotFoundError):
        service.update_event(9999, {"title": "No such event"})


def test_delete_event_removes_it_and_is_not_found_afterwards(service, event_payload):
    """REQ-005: deleting an existing event removes it permanently."""
    created = service.create_event(
        event_payload(
            title="Lunch",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
        )
    )
    event_id = _event_id(created)

    service.delete_event(event_id)

    assert service.list_occurrences(date(2025, 3, 1), date(2025, 3, 31)) == []
    with pytest.raises(NotFoundError):
        service.get_event(event_id)
    with pytest.raises(NotFoundError):
        service.delete_event(event_id)


def test_delete_unknown_event_raises_not_found(service):
    """REQ-005: deleting a missing event raises NotFoundError."""
    with pytest.raises(NotFoundError):
        service.delete_event(9999)


def test_get_unknown_event_raises_not_found(service):
    """REQ-004, REQ-005: fetching a missing event raises NotFoundError."""
    with pytest.raises(NotFoundError):
        service.get_event(9999)


# ---------------------------------------------------------------------------
# Weekly recurrence expansion
# ---------------------------------------------------------------------------


def test_weekly_count_series_expands_to_requested_number(service, weekly_count_payload):
    """REQ-010: a weekly series with a count produces exactly that many occurrences."""
    service.create_event(weekly_count_payload(title="Team Sync", count=3))

    occurrences = _sorted_occurrences(
        service, date(2025, 3, 1), date(2025, 3, 31)
    )

    assert [_occurrence_date(o) for o in occurrences] == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
    ]
    assert {_occurrence_title(o) for o in occurrences} == {"Team Sync"}


def test_weekly_until_series_expands_through_until_date(
    service, weekly_until_payload
):
    """REQ-010: a weekly series with an until date expands through that date."""
    service.create_event(
        weekly_until_payload(title="Team Sync", until_date="2025-04-07")
    )

    occurrences = _sorted_occurrences(
        service, date(2025, 3, 1), date(2025, 4, 30)
    )

    assert [_occurrence_date(o) for o in occurrences] == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
        date(2025, 3, 31),
        date(2025, 4, 7),
    ]


# ---------------------------------------------------------------------------
# Scoped mutations of recurring events
# ---------------------------------------------------------------------------


def test_single_occurrence_update_changes_only_selected_date(
    service, weekly_count_payload
):
    """REQ-012: editing one occurrence does not change the rest of the series."""
    created = service.create_event(
        weekly_count_payload(title="Team Sync", count=3)
    )
    event_id = _event_id(created)
    scope = _single_scope(service)

    service.update_event(
        event_id,
        {"title": "Team Sync (moved)"},
        scope=scope,
        occurrence_date=date(2025, 3, 17),
    )

    occurrences = _sorted_occurrences(
        service, date(2025, 3, 1), date(2025, 3, 31)
    )
    titles = {_occurrence_date(o): _occurrence_title(o) for o in occurrences}

    assert titles == {
        date(2025, 3, 10): "Team Sync",
        date(2025, 3, 17): "Team Sync (moved)",
        date(2025, 3, 24): "Team Sync",
    }


def test_single_occurrence_delete_removes_only_selected_date(
    service, weekly_count_payload
):
    """REQ-012: deleting one occurrence cancels only that date in the series."""
    created = service.create_event(
        weekly_count_payload(title="Team Sync", count=3)
    )
    event_id = _event_id(created)
    scope = _single_scope(service)

    service.delete_event(
        event_id, scope=scope, occurrence_date=date(2025, 3, 17)
    )

    occurrences = _sorted_occurrences(
        service, date(2025, 3, 1), date(2025, 3, 31)
    )

    assert [_occurrence_date(o) for o in occurrences] == [
        date(2025, 3, 10),
        date(2025, 3, 24),
    ]


def test_series_update_changes_all_occurrences(service, weekly_count_payload):
    """REQ-012: editing the whole series changes every occurrence."""
    created = service.create_event(
        weekly_count_payload(title="Team Sync", count=2)
    )
    event_id = _event_id(created)

    service.update_event(event_id, {"title": "Team Sync v2"}, scope="series")

    occurrences = _sorted_occurrences(
        service, date(2025, 3, 1), date(2025, 3, 31)
    )

    assert [_occurrence_title(o) for o in occurrences] == [
        "Team Sync v2",
        "Team Sync v2",
    ]


def test_series_delete_removes_all_occurrences(service, weekly_count_payload):
    """REQ-005, REQ-012: deleting the whole series removes every occurrence."""
    created = service.create_event(
        weekly_count_payload(title="Team Sync", count=3)
    )
    event_id = _event_id(created)

    service.delete_event(event_id, scope="series")

    assert service.list_occurrences(date(2025, 3, 1), date(2025, 3, 31)) == []
    with pytest.raises(NotFoundError):
        service.get_event(event_id)


def test_list_occurrences_batches_exception_lookups_for_series(
    service, repository, weekly_count_payload
):
    """REQ-012: exceptions for all series are fetched in one repository call."""
    first = service.create_event(
        weekly_count_payload(
            title="Series A",
            start="2025-03-10T09:00:00",
            end="2025-03-10T10:00:00",
            count=3,
        )
    )
    second = service.create_event(
        weekly_count_payload(
            title="Series B",
            start="2025-03-11T09:00:00",
            end="2025-03-11T10:00:00",
            count=3,
        )
    )
    scope = _single_scope(service)

    service.update_event(
        _event_id(first),
        {"title": "Series A moved"},
        scope=scope,
        occurrence_date=date(2025, 3, 17),
    )
    service.update_event(
        _event_id(second),
        {"title": "Series B moved"},
        scope=scope,
        occurrence_date=date(2025, 3, 18),
    )

    spy = _RepositorySpy(repository)
    query_service = EventService(spy, RecurrenceService())

    occurrences = _sorted_occurrences(
        query_service, date(2025, 3, 1), date(2025, 3, 31)
    )
    titles = {_occurrence_date(o): _occurrence_title(o) for o in occurrences}

    assert titles[date(2025, 3, 10)] == "Series A"
    assert titles[date(2025, 3, 17)] == "Series A moved"
    assert titles[date(2025, 3, 11)] == "Series B"
    assert titles[date(2025, 3, 18)] == "Series B moved"

    exception_calls = [
        name for name in spy.calls if "exception" in name.lower()
    ]
    assert len(exception_calls) == 1


# ---------------------------------------------------------------------------
# Range listing, search and persistence
# ---------------------------------------------------------------------------


def test_list_occurrences_returns_only_events_in_range(service, event_payload):
    """REQ-015: the repository range lookup returns only events inside the range."""
    service.create_event(
        event_payload(
            title="March",
            start="2025-03-31T09:00:00",
            end="2025-03-31T10:00:00",
        )
    )
    service.create_event(
        event_payload(
            title="April",
            start="2025-04-01T09:00:00",
            end="2025-04-01T10:00:00",
        )
    )

    occurrences = _sorted_occurrences(
        service, date(2025, 3, 1), date(2025, 3, 31)
    )

    assert [_occurrence_title(o) for o in occurrences] == ["March"]


def test_search_matches_title_case_insensitively(service, event_payload):
    """REQ-013: search is a case-insensitive substring match on the title."""
    service.create_event(
        event_payload(
            title="Team Sync",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        )
    )
    service.create_event(
        event_payload(
            title="Lunch",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
        )
    )

    results = service.search_events("team")

    assert len(results) == 1
    assert _field(results[0], "title") == "Team Sync"
    assert _as_iso(_field(results[0], "start")).startswith("2025-03-10T10:00:00")


def test_search_returns_empty_list_for_no_match(service, event_payload):
    """REQ-013: a search with no matching title returns an empty list."""
    service.create_event(event_payload(title="Team Sync"))
    service.create_event(
        event_payload(
            title="Lunch",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
        )
    )

    assert service.search_events("zzz") == []


def test_search_orders_results_by_start_ascending(service, event_payload):
    """REQ-013: search results are ordered by start date-time ascending."""
    service.create_event(
        event_payload(
            title="Team Sync Later",
            start="2025-03-12T10:00:00",
            end="2025-03-12T11:00:00",
        )
    )
    service.create_event(
        event_payload(
            title="Team Sync Earlier",
            start="2025-03-10T10:00:00",
            end="2025-03-10T11:00:00",
        )
    )

    results = service.search_events("sync")

    assert [_field(result, "title") for result in results] == [
        "Team Sync Earlier",
        "Team Sync Later",
    ]


def test_search_does_not_match_description(service, event_payload):
    """REQ-013: search covers the title only, not the description."""
    service.create_event(
        event_payload(
            title="Lunch",
            description="team meeting",
            start="2025-03-12T12:00:00",
            end="2025-03-12T13:00:00",
        )
    )

    assert service.search_events("team") == []


def test_ten_events_are_available_through_a_new_service_instance(
    service, repository, event_payload
):
    """REQ-015: saved events are available to a freshly constructed service."""
    for index in range(10):
        day = 10 + index
        service.create_event(
            event_payload(
                title=f"Event {index}",
                start=f"2025-03-{day:02d}T10:00:00",
                end=f"2025-03-{day:02d}T11:00:00",
            )
        )

    fresh_service = EventService(repository, RecurrenceService())
    occurrences = fresh_service.list_occurrences(
        date(2025, 3, 1), date(2025, 3, 31)
    )

    assert len(occurrences) == 10
    assert {_occurrence_title(o) for o in occurrences} == {
        f"Event {index}" for index in range(10)
    }
