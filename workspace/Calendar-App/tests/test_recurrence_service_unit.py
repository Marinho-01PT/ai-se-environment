"""Unit tests for the recurrence expansion of events into occurrences.

Covered requirements: REQ-006 (month view cells), REQ-007 (week view blocks),
REQ-010 (weekly recurrence), REQ-011 (rendering every occurrence) and
REQ-012 (single occurrence versus whole series edits/deletions).
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

import pytest

from calendar_app.domain.event import Event
from calendar_app.domain.event_exception import EventException
from calendar_app.domain.recurrence_rule import RecurrenceRule
from calendar_app.services.recurrence_service import RecurrenceService


MARCH_2025 = (date(2025, 3, 1), date(2025, 3, 31))
WEEK_OF_2025_03_10 = (date(2025, 3, 10), date(2025, 3, 16))
WEEK_OF_2025_03_17 = (date(2025, 3, 17), date(2025, 3, 23))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def recurrence_service() -> RecurrenceService:
    """A RecurrenceService instance (stateless)."""
    return RecurrenceService()


def _native(value: Any) -> Any:
    """Turn an ISO string into a ``date``/``datetime``, leaving other values alone."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        if "T" in value:
            return datetime.fromisoformat(value)
        return date.fromisoformat(value)
    return value


def _iso(value: Any) -> Any:
    """Serialise a ``date``/``datetime`` back to an ISO 8601 string."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _as_rule(value: Any) -> RecurrenceRule | None:
    if isinstance(value, RecurrenceRule):
        return value
    return RecurrenceRule.from_dict(value)


def _construct_event(payload: dict[str, Any]) -> Event:
    """Build an Event, tolerating the usual construction shapes."""
    string_payload = dict(payload)
    string_payload["start"] = _iso(payload["start"])
    string_payload["end"] = _iso(payload["end"])

    attempts = []
    from_dict = getattr(Event, "from_dict", None)
    if callable(from_dict):
        attempts.append(lambda: from_dict(dict(string_payload)))
        attempts.append(lambda: from_dict(dict(payload)))
    attempts.append(lambda: Event(**payload))
    attempts.append(lambda: Event(**string_payload))
    attempts.append(lambda: Event(dict(payload)))

    last_error: Exception | None = None
    for attempt in attempts:
        try:
            event = attempt()
        except Exception as exc:  # noqa: BLE001 - try the next construction shape
            last_error = exc
            continue
        if event is not None:
            return event
    raise AssertionError(f"Could not construct an Event: {last_error!r}")


def _settle_event(event: Event, recurrence: Any, event_id: int | None) -> None:
    """Attach the id and a RecurrenceRule if the constructor did not."""
    if event_id is not None and getattr(event, "id", None) is None:
        try:
            event.id = event_id
        except Exception:  # noqa: BLE001 - read-only attribute is acceptable
            pass

    if recurrence is None:
        return

    rule = _as_rule(recurrence)
    if rule is None:
        return

    current = getattr(event, "recurrence", None)
    if not isinstance(current, RecurrenceRule):
        try:
            event.recurrence = rule
        except Exception:  # noqa: BLE001 - read-only attribute is acceptable
            pass

    start = getattr(event, "start", None)
    stored = getattr(event, "recurrence", None)
    if isinstance(stored, RecurrenceRule) and isinstance(start, (datetime, date)):
        if getattr(stored, "weekday", None) is None:
            try:
                stored.weekday = start.weekday()
            except Exception:  # noqa: BLE001 - property without setter
                pass


def _make_event(
    title: str = "Team Sync",
    start: Any = "2025-03-10T09:00:00",
    end: Any = "2025-03-10T10:00:00",
    *,
    all_day: bool = False,
    description: str = "",
    recurrence: Any = None,
    event_id: int | None = 1,
) -> Event:
    """Build an Event for the given data."""
    payload = {
        "title": title,
        "start": _native(start),
        "end": _native(end),
        "all_day": all_day,
        "description": description,
        "recurrence": recurrence,
    }
    event = _construct_event(payload)
    _settle_event(event, recurrence, event_id)
    return event


def _dates(occurrences: list[Any]) -> list[date]:
    return [occurrence.occurrence_date for occurrence in occurrences]


def _expanded(service: RecurrenceService, event: Event, bounds: tuple[date, date]) -> list[Any]:
    return service.expand(event, bounds[0], bounds[1])


# ---------------------------------------------------------------------------
# Weekly recurrence limits (REQ-010)
# ---------------------------------------------------------------------------


def test_weekly_until_date_expands_to_five_occurrences(recurrence_service):
    """REQ-010: weekly repetition until 2025-04-07 yields exactly five occurrences."""
    event = _make_event(
        title="Team Sync",
        start="2025-03-10T09:00:00",
        end="2025-03-10T10:00:00",
        recurrence={"frequency": "weekly", "until_date": "2025-04-07"},
    )

    occurrences = recurrence_service.expand(event, date(2025, 3, 1), date(2025, 5, 31))

    assert sorted(_dates(occurrences)) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
        date(2025, 3, 31),
        date(2025, 4, 7),
    ]
    assert {occurrence.title for occurrence in occurrences} == {"Team Sync"}
    assert all(occurrence.is_recurring for occurrence in occurrences)


def test_weekly_until_date_does_not_extend_beyond_the_end_date(recurrence_service):
    """REQ-010: the series never produces an occurrence after its until date."""
    event = _make_event(
        recurrence={"frequency": "weekly", "until_date": "2025-04-07"},
    )

    occurrences = recurrence_service.expand(event, date(2025, 1, 1), date(2025, 12, 31))

    assert len(occurrences) == 5
    assert max(_dates(occurrences)) == date(2025, 4, 7)


def test_weekly_count_expands_to_three_occurrences(recurrence_service):
    """REQ-010: a weekly series with 3 occurrences ends on 2025-03-24."""
    event = _make_event(
        start="2025-03-10T09:00:00",
        end="2025-03-10T10:00:00",
        recurrence={"frequency": "weekly", "count": 3},
    )

    occurrences = recurrence_service.expand(event, date(2025, 1, 1), date(2025, 12, 31))

    assert sorted(_dates(occurrences)) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
    ]


def test_weekly_occurrences_keep_the_start_time_and_weekday(recurrence_service):
    """REQ-010/REQ-011: every occurrence is on the start weekday at the start time."""
    event = _make_event(
        start="2025-03-10T09:00:00",
        end="2025-03-10T10:00:00",
        recurrence={"frequency": "weekly", "count": 3},
    )

    occurrences = recurrence_service.expand(event, date(2025, 3, 1), date(2025, 3, 31))

    assert len(occurrences) == 3
    for occurrence in occurrences:
        assert occurrence.occurrence_date.weekday() == 0
        assert occurrence.start == datetime.combine(occurrence.occurrence_date, time(9, 0))
        assert occurrence.end == datetime.combine(occurrence.occurrence_date, time(10, 0))


# ---------------------------------------------------------------------------
# Range clipping (REQ-006, REQ-011)
# ---------------------------------------------------------------------------


def test_expand_returns_only_occurrences_inside_the_requested_range(recurrence_service):
    """REQ-006: a range starting mid-series returns only the intersecting occurrences."""
    event = _make_event(
        recurrence={"frequency": "weekly", "count": 3},
    )

    occurrences = recurrence_service.expand(event, date(2025, 3, 17), date(2025, 3, 24))

    assert sorted(_dates(occurrences)) == [date(2025, 3, 17), date(2025, 3, 24)]


def test_expand_returns_no_occurrences_for_a_range_before_the_series(recurrence_service):
    """REQ-006: a range that does not intersect the series yields no entries."""
    event = _make_event(
        recurrence={"frequency": "weekly", "count": 3},
    )

    occurrences = recurrence_service.expand(event, date(2025, 1, 1), date(2025, 2, 28))

    assert occurrences == []


def test_recurring_series_appears_in_each_week_of_the_month(recurrence_service):
    """REQ-011: the month view shows the title on the three weekly occurrence dates."""
    event = _make_event(
        recurrence={"frequency": "weekly", "count": 3},
    )

    occurrences = recurrence_service.expand(event, *MARCH_2025)

    assert sorted(_dates(occurrences)) == [
        date(2025, 3, 10),
        date(2025, 3, 17),
        date(2025, 3, 24),
    ]
    assert {occurrence.title for occurrence in occurrences} == {"Team Sync"}


# ---------------------------------------------------------------------------
# Plain one-off events (REQ-006, REQ-007)
# ---------------------------------------------------------------------------


def test_plain_event_becomes_a_single_occurrence(recurrence_service):
    """REQ-007: a one-off timed event becomes exactly one occurrence with its times."""
    event = _make_event(
        title="Standup",
        start="2025-03-10T10:00:00",
        end="2025-03-10T11:30:00",
    )

    occurrences = recurrence_service.expand(event, *MARCH_2025)

    assert len(occurrences) == 1
    occurrence = occurrences[0]
    assert occurrence.occurrence_date == date(2025, 3, 10)
    assert occurrence.start == datetime(2025, 3, 10, 10, 0)
    assert occurrence.end == datetime(2025, 3, 10, 11, 30)
    assert occurrence.all_day is False
    assert occurrence.is_recurring is False
    assert occurrence.title == "Standup"


def test_plain_event_outside_the_range_yields_no_occurrence(recurrence_service):
    """REQ-006: a month without events expands to an empty occurrence list."""
    event = _make_event(
        title="Standup",
        start="2025-03-10T10:00:00",
        end="2025-03-10T11:30:00",
    )

    occurrences = recurrence_service.expand(event, date(2025, 2, 1), date(2025, 2, 28))

    assert occurrences == []


def test_week_view_range_contains_the_timed_event(recurrence_service):
    """REQ-007: the week of 2025-03-10 contains the 10:00-11:30 block of that Monday."""
    event = _make_event(
        title="Workshop",
        start="2025-03-10T10:00:00",
        end="2025-03-10T11:30:00",
    )

    occurrences = recurrence_service.expand(event, *WEEK_OF_2025_03_10)

    assert len(occurrences) == 1
    assert occurrences[0].occurrence_date == date(2025, 3, 10)
    assert occurrences[0].start == datetime(2025, 3, 10, 10, 0)
    assert occurrences[0].end == datetime(2025, 3, 10, 11, 30)


def test_week_view_range_of_another_week_has_no_occurrences(recurrence_service):
    """REQ-007: the following week contains no block for an event of 2025-03-10."""
    event = _make_event(
        title="Workshop",
        start="2025-03-10T10:00:00",
        end="2025-03-10T11:30:00",
    )

    occurrences = recurrence_service.expand(event, *WEEK_OF_2025_03_17)

    assert occurrences == []


def test_multi_day_timed_event_covers_each_day(recurrence_service):
    """REQ-006: a timed event spanning 10-12 March appears in every covered day cell."""
    event = _make_event(
        title="Conference",
        start="2025-03-10T10:00:00",
        end="2025-03-12T12:00:00",
    )

    occurrences = recurrence_service.expand(event, *MARCH_2025)

    assert sorted(_dates(occurrences)) == [
        date(2025, 3, 10),
        date(2025, 3, 11),
        date(2025, 3, 12),
    ]
    assert {occurrence.title for occurrence in occurrences} == {"Conference"}


def test_multi_day_all_day_event_covers_each_day(recurrence_service):
    """REQ-006: an all-day event from 10 to 12 March appears in all three day cells."""
    event = _make_event(
        title="Holiday",
        start="2025-03-10",
        end="2025-03-12",
        all_day=True,
    )

    occurrences = recurrence_service.expand(event, *MARCH_2025)

    assert sorted(_dates(occurrences)) == [
        date(2025, 3, 10),
        date(2025, 3, 11),
        date(2025, 3, 12),
    ]
    assert all(occurrence.all_day for occurrence in occurrences)


# ---------------------------------------------------------------------------
# Single-occurrence exceptions (REQ-012)
# ---------------------------------------------------------------------------


def _two_occurrence_series(recurrence_service: RecurrenceService) -> tuple[Event, list[Any]]:
    event = _make_event(
        recurrence={"frequency": "weekly", "count": 2},
    )
    occurrences = recurrence_service.expand(event, *MARCH_2025)
    assert sorted(_dates(occurrences)) == [date(2025, 3, 10), date(2025, 3, 17)]
    return event, occurrences


def test_exception_override_changes_only_the_target_occurrence(recurrence_service):
    """REQ-012: editing 2025-03-17 keeps 2025-03-10 with the original title."""
    event, occurrences = _two_occurrence_series(recurrence_service)
    exceptions = [
        EventException(
            event_id=getattr(event, "id", None),
            occurrence_date=date(2025, 3, 17),
            override_data={"title": "Team Sync (moved)"},
        )
    ]

    updated = recurrence_service.apply_exceptions(occurrences, exceptions)

    by_date = {occurrence.occurrence_date: occurrence for occurrence in updated}
    assert len(updated) == 2
    assert by_date[date(2025, 3, 17)].title == "Team Sync (moved)"
    assert by_date[date(2025, 3, 10)].title == "Team Sync"


def test_exception_cancellation_removes_only_the_target_occurrence(recurrence_service):
    """REQ-012: deleting 2025-03-10 leaves the 2025-03-17 occurrence untouched."""
    event, occurrences = _two_occurrence_series(recurrence_service)
    exceptions = [
        EventException(
            event_id=getattr(event, "id", None),
            occurrence_date=date(2025, 3, 10),
            cancelled=True,
        )
    ]

    remaining = recurrence_service.apply_exceptions(occurrences, exceptions)

    assert [occurrence.occurrence_date for occurrence in remaining] == [date(2025, 3, 17)]


def test_exception_for_another_date_is_ignored(recurrence_service):
    """REQ-012: an exception that does not match an occurrence changes nothing."""
    event, occurrences = _two_occurrence_series(recurrence_service)
    exceptions = [
        EventException(
            event_id=getattr(event, "id", None),
            occurrence_date=date(2025, 4, 7),
            cancelled=True,
        )
    ]

    remaining = recurrence_service.apply_exceptions(occurrences, exceptions)

    assert sorted(_dates(remaining)) == [date(2025, 3, 10), date(2025, 3, 17)]


def test_cancelling_every_occurrence_removes_the_series(recurrence_service):
    """REQ-012: cancelling all occurrences of a series leaves no occurrence behind."""
    event, occurrences = _two_occurrence_series(recurrence_service)
    exceptions = [
        EventException(
            event_id=getattr(event, "id", None),
            occurrence_date=occurrence_date,
            cancelled=True,
        )
        for occurrence_date in (date(2025, 3, 10), date(2025, 3, 17))
    ]

    remaining = recurrence_service.apply_exceptions(occurrences, exceptions)

    assert remaining == []
