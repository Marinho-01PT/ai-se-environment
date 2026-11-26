"""Unit tests for the SQLite persistence gateway ``EventRepository``.

The tests cover schema creation, the save/update/delete/read round trip, range
queries for plain overlapping events and for intersecting weekly series, the
batched exception lookup keyed by series and original occurrence date,
case-insensitive title search with ascending start ordering, and the durability
of committed rows after the same database file is reopened.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from calendar_app.domain.event import Event
from calendar_app.domain.event_exception import EventException
from calendar_app.persistence.event_repository import EventRepository


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_event(
    title: str = "Team Sync",
    start: str = "2025-03-10T10:00:00",
    end: str = "2025-03-10T11:00:00",
    **overrides,
) -> Event:
    """Build a validated :class:`Event` from the fields the repository stores."""
    data = {
        "title": title,
        "start": start,
        "end": end,
        "all_day": False,
        "description": "",
    }
    data.update(overrides)
    event = Event(data)
    event.validate()
    return event


def make_weekly(
    title: str = "Team Sync",
    start: str = "2025-03-10T09:00:00",
    end: str = "2025-03-10T10:00:00",
    *,
    until_date: str | None = None,
    count: int | None = None,
) -> Event:
    """Build a validated weekly series event, limited by end date or count."""
    recurrence: dict = {"frequency": "weekly"}
    if until_date is not None:
        recurrence["until_date"] = until_date
    if count is not None:
        recurrence["count"] = count
    return make_event(title, start, end, recurrence=recurrence)


def titles(events: list[Event]) -> list[str]:
    return [event.title for event in events]


def ids(events: list[Event]) -> list[int]:
    return [event.id for event in events]


# ---------------------------------------------------------------------------
# Schema creation and basic round trip
# ---------------------------------------------------------------------------


def test_init_schema_is_idempotent_and_enables_storage(tmp_db_path):
    """REQ-015: the schema is created in the SQLite file and can be created twice."""
    first = EventRepository(str(tmp_db_path))
    first.init_schema()
    first.init_schema()
    saved = first.save(make_event())

    assert saved.id is not None

    reopened = EventRepository(str(tmp_db_path))
    reopened.init_schema()
    stored = reopened.find_by_id(saved.id)

    assert stored is not None
    assert stored.to_dict() == saved.to_dict()


def test_save_assigns_distinct_ids(repository):
    """REQ-015: every saved event receives its own identifier."""
    first = repository.save(make_event("First"))
    second = repository.save(make_event("Second", "2025-03-11T10:00:00", "2025-03-11T11:00:00"))

    assert first.id is not None
    assert second.id is not None
    assert first.id != second.id


def test_find_by_id_returns_the_stored_event(repository):
    """REQ-015: a stored event is read back with unchanged title, date and time."""
    saved = repository.save(make_event("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"))

    stored = repository.find_by_id(saved.id)

    assert stored is not None
    assert stored.to_dict() == saved.to_dict()
    assert stored.title == "Team Sync"


def test_find_by_id_returns_none_for_unknown_id(repository):
    """REQ-015: an unknown id yields None instead of raising."""
    assert repository.find_by_id(987654) is None


def test_update_overwrites_stored_values(repository):
    """REQ-015: an update is written to the database and visible on the next read."""
    saved = repository.save(make_event("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"))

    loaded = repository.find_by_id(saved.id)
    loaded.apply_changes(
        {
            "title": "Team Sync (moved)",
            "start": "2025-03-11T14:00:00",
            "end": "2025-03-11T15:30:00",
        }
    )
    repository.update(loaded)

    reloaded = repository.find_by_id(saved.id)
    assert reloaded.title == "Team Sync (moved)"
    assert reloaded.to_dict() == loaded.to_dict()


def test_delete_removes_the_event(repository):
    """REQ-015: a deleted event is gone from the database for good."""
    saved = repository.save(make_event())

    repository.delete(saved.id)

    assert repository.find_by_id(saved.id) is None
    assert repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31)) == []


# ---------------------------------------------------------------------------
# Range queries (month view data source)
# ---------------------------------------------------------------------------


def test_find_in_range_returns_event_spanning_several_days(repository):
    """REQ-006: a 10-12 March event is found by the March month range."""
    spanning = repository.save(
        make_event("Conference", "2025-03-10T09:00:00", "2025-03-12T17:00:00")
    )

    march = repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31))

    assert ids(march) == [spanning.id]


def test_find_in_range_finds_spanning_event_on_a_single_middle_day(repository):
    """REQ-006: the spanning event appears on each covered day (10, 11 and 12 March)."""
    spanning = repository.save(
        make_event("Conference", "2025-03-10T09:00:00", "2025-03-12T17:00:00")
    )

    for day in (10, 11, 12):
        results = repository.find_in_range(date(2025, 3, day), date(2025, 3, day))
        assert ids(results) == [spanning.id]


def test_find_in_range_excludes_events_outside_the_range(repository):
    """REQ-006: only events overlapping the requested range are returned."""
    repository.save(make_event("Later", "2025-04-01T09:00:00", "2025-04-01T10:00:00"))
    repository.save(make_event("Earlier", "2025-02-20T09:00:00", "2025-02-20T10:00:00"))

    assert repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31)) == []


def test_find_in_range_returns_empty_list_for_month_without_events(repository):
    """REQ-006: February 2025 without events yields an empty result, not an error."""
    repository.save(make_event("March event", "2025-03-10T10:00:00", "2025-03-10T11:00:00"))

    assert repository.find_in_range(date(2025, 2, 1), date(2025, 2, 28)) == []


def test_find_in_range_includes_all_day_events_on_range_borders(repository):
    """REQ-006: all-day events on the first and last day of the range are returned."""
    first_day = repository.save(
        make_event("Kickoff", "2025-03-01", "2025-03-01", all_day=True)
    )
    last_day = repository.save(
        make_event("Wrap-up", "2025-03-31", "2025-03-31", all_day=True)
    )

    march = repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31))

    assert sorted(ids(march)) == sorted([first_day.id, last_day.id])


def test_find_in_range_returns_plain_events_and_series_together(repository):
    """REQ-006: a month listing contains both one-off events and recurring series."""
    plain = repository.save(make_event("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00"))
    series = repository.save(make_weekly("Team Sync", until_date="2025-04-07"))

    march = repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31))

    assert sorted(ids(march)) == sorted([plain.id, series.id])
    assert repository.find_by_id(series.id).is_recurring() is True


def test_find_in_range_includes_series_whose_occurrences_intersect_range(repository):
    """REQ-006: a weekly series running into March is returned for the March range."""
    series = repository.save(
        make_weekly(
            "Team Sync",
            "2025-01-06T09:00:00",
            "2025-01-06T10:00:00",
            until_date="2025-03-31",
        )
    )

    ids_in_march = ids(repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31)))

    assert ids_in_march == [series.id]


def test_find_in_range_excludes_series_that_ended_before_range(repository):
    """REQ-006: a series ending in February is not listed for March."""
    repository.save(
        make_weekly(
            "Team Sync",
            "2025-01-06T09:00:00",
            "2025-01-06T10:00:00",
            until_date="2025-02-24",
        )
    )

    assert repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31)) == []


def test_find_in_range_excludes_series_starting_after_range(repository):
    """REQ-006: a series anchored in April is not listed for March."""
    repository.save(
        make_weekly(
            "Team Sync",
            "2025-04-14T09:00:00",
            "2025-04-14T10:00:00",
            until_date="2025-05-05",
        )
    )

    assert repository.find_in_range(date(2025, 3, 1), date(2025, 3, 31)) == []


# ---------------------------------------------------------------------------
# Title search (REQ-013)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("query", ["team", "TEAM", "Team", "eam S"])
def test_search_by_title_is_a_case_insensitive_substring_match(repository, query):
    """REQ-013: any casing of a title substring finds the matching event."""
    repository.save(make_event("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"))
    repository.save(make_event("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00"))

    results = repository.search_by_title(query)

    assert titles(results) == ["Team Sync"]


def test_search_by_title_orders_results_by_start_ascending(repository):
    """REQ-013: matching events are listed by start date-time ascending."""
    repository.save(
        make_event("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00")
    )
    repository.save(
        make_event("Team Sync Planning", "2025-03-09T09:00:00", "2025-03-09T10:00:00")
    )
    repository.save(make_event("Lunch", "2025-03-08T12:00:00", "2025-03-08T13:00:00"))

    results = repository.search_by_title("team")

    assert titles(results) == ["Team Sync Planning", "Team Sync"]


def test_search_by_title_returns_empty_list_when_nothing_matches(repository):
    """REQ-013: a query without matches yields an empty list ('No events found')."""
    repository.save(make_event("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"))
    repository.save(make_event("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00"))

    assert repository.search_by_title("zzz") == []


def test_search_by_title_does_not_search_descriptions(repository):
    """REQ-013: the description is not part of the searchable text."""
    repository.save(
        make_event(
            "Lunch",
            "2025-03-12T12:00:00",
            "2025-03-12T13:00:00",
            description="team lunch with the whole team",
        )
    )

    assert repository.search_by_title("team") == []


# ---------------------------------------------------------------------------
# Exception records for single occurrences
# ---------------------------------------------------------------------------


def test_find_exceptions_for_groups_records_by_series_and_occurrence_date(repository):
    """REQ-015: cancellation and override records are read back per series and date."""
    series = repository.save(make_weekly("Team Sync", until_date="2025-04-07"))
    other = repository.save(
        make_weekly(
            "Retro",
            "2025-03-11T09:00:00",
            "2025-03-11T10:00:00",
            until_date="2025-04-08",
        )
    )

    repository.save_exception(
        EventException(
            event_id=series.id,
            occurrence_date=date(2025, 3, 17),
            cancelled=True,
        )
    )
    repository.save_exception(
        EventException(
            event_id=series.id,
            occurrence_date=date(2025, 3, 24),
            override_data={"title": "Moved Sync"},
        )
    )
    repository.save_exception(
        EventException(
            event_id=other.id,
            occurrence_date=date(2025, 3, 18),
            cancelled=True,
        )
    )

    grouped = repository.find_exceptions_for([series.id])

    assert set(grouped) == {series.id}
    by_date = {exc.occurrence_date: exc for exc in grouped[series.id]}
    assert set(by_date) == {date(2025, 3, 17), date(2025, 3, 24)}
    assert by_date[date(2025, 3, 17)].event_id == series.id
    assert by_date[date(2025, 3, 17)].cancelled is True
    assert by_date[date(2025, 3, 24)].cancelled is False
    assert by_date[date(2025, 3, 24)].override_data == {"title": "Moved Sync"}


def test_find_exceptions_for_reports_no_records_for_series_without_exceptions(repository):
    """REQ-015: a series without exception records yields no entries for its id."""
    series = repository.save(make_weekly("Team Sync", until_date="2025-04-07"))

    grouped = repository.find_exceptions_for([series.id])

    assert grouped.get(series.id, []) == []


def test_find_exceptions_for_batches_several_series_in_one_call(repository):
    """REQ-015: one call returns the exception records of every requested series."""
    first = repository.save(make_weekly("Team Sync", until_date="2025-04-07"))
    second = repository.save(
        make_weekly(
            "Retro",
            "2025-03-11T09:00:00",
            "2025-03-11T10:00:00",
            until_date="2025-04-08",
        )
    )
    repository.save_exception(
        EventException(event_id=first.id, occurrence_date=date(2025, 3, 17), cancelled=True)
    )
    repository.save_exception(
        EventException(event_id=second.id, occurrence_date=date(2025, 3, 18), cancelled=True)
    )

    grouped = repository.find_exceptions_for([first.id, second.id])

    assert {key: [exc.occurrence_date for exc in value] for key, value in grouped.items()} == {
        first.id: [date(2025, 3, 17)],
        second.id: [date(2025, 3, 18)],
    }


# ---------------------------------------------------------------------------
# Durability of committed rows (REQ-015, NFR-003)
# ---------------------------------------------------------------------------


def test_ten_events_are_unchanged_after_reopening_the_database_file(tmp_db_path):
    """REQ-015: 10 committed events read back unchanged after a reopen (page reload)."""
    writer = EventRepository(str(tmp_db_path))
    writer.init_schema()

    expected: dict[int, dict] = {}
    for index in range(10):
        day = (date(2025, 3, 1) + timedelta(days=index)).isoformat()
        saved = writer.save(
            make_event(f"Event {index}", f"{day}T09:00:00", f"{day}T10:00:00")
        )
        expected[saved.id] = saved.to_dict()
    del writer

    reader = EventRepository(str(tmp_db_path))
    reader.init_schema()
    reloaded = reader.find_in_range(date(2025, 3, 1), date(2025, 3, 31))

    assert len(reloaded) == 10
    assert {event.id: event.to_dict() for event in reloaded} == expected
    assert titles(reader.search_by_title("Event")) == sorted(
        expected_values["title"] for expected_values in expected.values()
    )


def test_thousand_events_survive_a_reopen_without_loss_or_change(tmp_db_path):
    """NFR-003: 1,000 stored events are all readable and unaltered after a reopen."""
    writer = EventRepository(str(tmp_db_path))
    writer.init_schema()

    expected: dict[int, dict] = {}
    for index in range(1_000):
        day = (date(2025, 1, 1) + timedelta(days=index % 365)).isoformat()
        saved = writer.save(
            make_event(f"Event {index:04d}", f"{day}T09:00:00", f"{day}T10:00:00")
        )
        expected[saved.id] = saved.to_dict()
    del writer

    reader = EventRepository(str(tmp_db_path))
    reader.init_schema()
    reloaded = reader.find_in_range(date(2025, 1, 1), date(2025, 12, 31))

    assert len(reloaded) == 1_000
    assert {event.id: event.to_dict() for event in reloaded} == expected


def test_update_and_delete_are_visible_after_reopening_the_database_file(tmp_db_path):
    """REQ-015: an edited event stays edited and a deleted one stays gone after a reopen."""
    writer = EventRepository(str(tmp_db_path))
    writer.init_schema()
    kept = writer.save(make_event("Team Sync", "2025-03-10T10:00:00", "2025-03-10T11:00:00"))
    removed = writer.save(
        make_event("Lunch", "2025-03-12T12:00:00", "2025-03-12T13:00:00")
    )

    loaded = writer.find_by_id(kept.id)
    loaded.apply_changes(
        {"title": "Team Sync (moved)", "start": "2025-03-11T14:00:00", "end": "2025-03-11T15:00:00"}
    )
    writer.update(loaded)
    writer.delete(removed.id)
    del writer

    reader = EventRepository(str(tmp_db_path))
    reader.init_schema()

    assert reader.find_by_id(kept.id).title == "Team Sync (moved)"
    assert reader.find_by_id(removed.id) is None
    assert ids(reader.find_in_range(date(2025, 3, 1), date(2025, 3, 31))) == [kept.id]
