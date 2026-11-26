"""Unit tests for the Event entity and the weekly RecurrenceRule.

These tests exercise the domain layer directly (no database, no HTTP) and pin the
user-facing validation messages promised by REQ-001, REQ-002, REQ-003, REQ-009
and REQ-010.
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest

from calendar_app.domain.errors import ValidationError
from calendar_app.domain.event import (
    DESCRIPTION_MAX_LENGTH,
    DESCRIPTION_TOO_LONG_MESSAGE,
    END_AFTER_START_MESSAGE,
    START_REQUIRED_MESSAGE,
    TITLE_MAX_LENGTH,
    TITLE_REQUIRED_MESSAGE,
    TITLE_TOO_LONG_MESSAGE,
    Event,
)
from calendar_app.domain.recurrence_rule import (
    END_BEFORE_START_MESSAGE,
    LIMIT_MESSAGE,
    WEEKLY_FREQUENCY,
    RecurrenceRule,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def timed_payload(**overrides) -> dict:
    """Payload for a valid one-off timed event, with per-test overrides."""
    payload = {
        "title": "Team Sync",
        "start": "2025-03-10T10:00:00",
        "end": "2025-03-10T11:00:00",
        "all_day": False,
        "description": "",
        "recurrence": None,
    }
    payload.update(overrides)
    return payload


def all_day_payload(**overrides) -> dict:
    """Payload for a valid all-day event on 2025-03-10 (REQ-009)."""
    payload = {
        "title": "Holiday",
        "start": "2025-03-10",
        "end": "2025-03-10",
        "all_day": True,
        "description": "",
        "recurrence": None,
    }
    payload.update(overrides)
    return payload


def build_and_validate(payload: dict) -> Event:
    """Construct an Event and run its validation.

    The Event may validate while loading or only when ``validate()`` is called;
    running both keeps the tests independent of that implementation choice.
    """
    event = Event(payload)
    event.validate()
    return event


def as_datetime(value: object) -> datetime:
    """Parse an ISO value coming out of ``Event.to_dict()``."""
    return datetime.fromisoformat(str(value))


# ---------------------------------------------------------------------------
# REQ-001 - creating a one-off event
# ---------------------------------------------------------------------------


def test_creates_valid_one_off_event():
    """REQ-001: a title, start and end date-time produce a valid event."""
    event = build_and_validate(timed_payload())

    data = event.to_dict()
    assert data["title"] == "Team Sync"
    assert as_datetime(data["start"]) == datetime(2025, 3, 10, 10, 0)
    assert as_datetime(data["end"]) == datetime(2025, 3, 10, 11, 0)
    assert data["all_day"] is False
    assert data["recurrence"] is None
    assert event.is_recurring() is False


def test_serialises_the_detail_fields():
    """REQ-001: the detail serialisation carries title, times, flag and description."""
    event = build_and_validate(timed_payload(description="Weekly sync"))

    data = event.to_dict()
    assert {
        "title",
        "start",
        "end",
        "all_day",
        "description",
    } <= set(data)
    assert data["description"] == "Weekly sync"


def test_empty_description_is_stored_as_empty_string():
    """REQ-001: leaving the description empty is allowed and stays empty."""
    event = build_and_validate(timed_payload(description=""))

    assert event.to_dict()["description"] == ""


def test_missing_description_defaults_to_empty_string():
    """REQ-001: an omitted description behaves like an empty description."""
    payload = timed_payload()
    payload.pop("description")

    event = build_and_validate(payload)

    assert event.to_dict()["description"] == ""


def test_accepts_description_of_exactly_1000_characters():
    """REQ-001: a description of 0-1000 characters is accepted."""
    assert DESCRIPTION_MAX_LENGTH == 1000
    description = "d" * DESCRIPTION_MAX_LENGTH

    event = build_and_validate(timed_payload(description=description))

    assert event.to_dict()["description"] == description


def test_rejects_description_longer_than_1000_characters():
    """REQ-001: a description above 1000 characters is rejected."""
    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(timed_payload(description="d" * 1001))

    assert str(excinfo.value) == DESCRIPTION_TOO_LONG_MESSAGE


# ---------------------------------------------------------------------------
# REQ-002 - title validation
# ---------------------------------------------------------------------------


def test_accepts_title_of_exactly_120_characters():
    """REQ-002: a 120 character title is still valid."""
    assert TITLE_MAX_LENGTH == 120
    title = "t" * TITLE_MAX_LENGTH

    event = build_and_validate(timed_payload(title=title))

    assert event.to_dict()["title"] == title


def test_rejects_empty_title_with_required_message():
    """REQ-002: an empty title is rejected with "Title is required"."""
    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(timed_payload(title=""))

    assert str(excinfo.value) == TITLE_REQUIRED_MESSAGE


def test_rejects_missing_title_with_required_message():
    """REQ-002: a missing title is rejected with "Title is required"."""
    payload = timed_payload()
    payload.pop("title")

    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(payload)

    assert str(excinfo.value) == TITLE_REQUIRED_MESSAGE


def test_rejects_title_of_121_characters():
    """REQ-002: a 121 character title is rejected with the length message."""
    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(timed_payload(title="t" * 121))

    assert str(excinfo.value) == TITLE_TOO_LONG_MESSAGE


# ---------------------------------------------------------------------------
# REQ-003 - time range validation
# ---------------------------------------------------------------------------


def test_rejects_end_before_start():
    """REQ-003: end 10:00 with start 11:00 is rejected."""
    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(
            timed_payload(start="2025-03-10T11:00:00", end="2025-03-10T10:00:00")
        )

    assert str(excinfo.value) == END_AFTER_START_MESSAGE


def test_rejects_end_equal_to_start():
    """REQ-003: an end equal to the start is rejected, the range must be non-empty."""
    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(
            timed_payload(start="2025-03-10T10:00:00", end="2025-03-10T10:00:00")
        )

    assert str(excinfo.value) == END_AFTER_START_MESSAGE


def test_accepts_end_one_minute_after_start():
    """REQ-003: the shortest sensible range is accepted."""
    event = build_and_validate(
        timed_payload(start="2025-03-10T10:00:00", end="2025-03-10T10:01:00")
    )

    data = event.to_dict()
    assert as_datetime(data["end"]) - as_datetime(data["start"]).__class__(
        2025, 3, 10, 10, 0
    ) == as_datetime(data["end"]) - as_datetime(data["start"])


def test_rejects_missing_start_with_start_required_message():
    """REQ-003: an event without a start date-time is rejected."""
    payload = timed_payload()
    payload.pop("start")

    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(payload)

    assert str(excinfo.value) == START_REQUIRED_MESSAGE


# ---------------------------------------------------------------------------
# REQ-009 - all-day events
# ---------------------------------------------------------------------------


def test_all_day_event_with_date_only_is_valid():
    """REQ-009: an all-day event needs only a date, no start or end time."""
    event = build_and_validate(all_day_payload())

    data = event.to_dict()
    assert data["all_day"] is True
    assert data["title"] == "Holiday"


def test_all_day_event_starts_at_midnight_without_time_label():
    """REQ-009: the all-day date is normalised to midnight so no time label is shown."""
    event = build_and_validate(all_day_payload())

    start = as_datetime(event.to_dict()["start"])
    assert start.date() == date(2025, 3, 10)
    assert start.time() == time(0, 0)


def test_all_day_event_has_a_non_empty_range():
    """REQ-009: the normalised all-day range still satisfies the end-after-start rule."""
    event = build_and_validate(all_day_payload())

    data = event.to_dict()
    assert as_datetime(data["end"]) >= as_datetime(data["start"])


def test_timed_event_is_not_flagged_as_all_day_by_default():
    """REQ-009: without the all-day flag an event keeps its start and end times."""
    payload = timed_payload()
    payload.pop("all_day")

    event = build_and_validate(payload)

    data = event.to_dict()
    assert data["all_day"] is False
    assert as_datetime(data["start"]).time() == time(10, 0)


# ---------------------------------------------------------------------------
# REQ-010 - weekly recurrence anchored on the start weekday
# ---------------------------------------------------------------------------


def test_recurring_event_anchors_rule_on_start_weekday():
    """REQ-010: the weekly rule is anchored on the weekday of the start date."""
    event = build_and_validate(
        timed_payload(
            start="2025-03-10T09:00:00",
            end="2025-03-10T10:00:00",
            recurrence={"frequency": "weekly", "count": 3},
        )
    )

    data = event.to_dict()
    recurrence = data["recurrence"]
    assert event.is_recurring() is True
    assert recurrence["frequency"] == WEEKLY_FREQUENCY
    assert recurrence["count"] == 3
    assert recurrence["weekday"] == date(2025, 3, 10).weekday()


def test_recurring_event_with_until_date_is_valid():
    """REQ-010: a weekly series limited by an end date is accepted."""
    event = build_and_validate(
        timed_payload(
            start="2025-03-10T09:00:00",
            end="2025-03-10T10:00:00",
            recurrence={"frequency": "weekly", "until_date": "2025-04-07"},
        )
    )

    recurrence = event.to_dict()["recurrence"]
    assert recurrence["frequency"] == WEEKLY_FREQUENCY
    assert str(recurrence["until_date"]).startswith("2025-04-07")


def test_recurring_event_without_limit_is_rejected():
    """REQ-010: weekly recurrence needs either an end date or a count."""
    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(
            timed_payload(
                start="2025-03-10T09:00:00",
                end="2025-03-10T10:00:00",
                recurrence={"frequency": "weekly"},
            )
        )

    assert str(excinfo.value) == LIMIT_MESSAGE


def test_recurring_event_with_until_date_before_start_is_rejected():
    """REQ-010: the recurrence end date may not precede the series start."""
    with pytest.raises(ValidationError) as excinfo:
        build_and_validate(
            timed_payload(
                start="2025-03-10T09:00:00",
                end="2025-03-10T10:00:00",
                recurrence={"frequency": "weekly", "until_date": "2025-03-01"},
            )
        )

    assert str(excinfo.value) == END_BEFORE_START_MESSAGE


def test_recurrence_rule_from_dict_returns_none_for_no_rule():
    """REQ-001: an event without recurrence data has no recurrence rule."""
    assert RecurrenceRule.from_dict(None) is None


def test_weekly_rule_with_count_validates_and_serialises():
    """REQ-010: a weekly rule limited by count validates and serialises its limit."""
    rule = RecurrenceRule(frequency=WEEKLY_FREQUENCY, count=3)

    rule.validate(datetime(2025, 3, 10, 9, 0))

    data = rule.to_dict()
    assert data["frequency"] == WEEKLY_FREQUENCY
    assert data["count"] == 3


def test_weekly_rule_with_until_date_validates():
    """REQ-010: a weekly rule limited by an end date validates."""
    rule = RecurrenceRule(frequency=WEEKLY_FREQUENCY, until_date=date(2025, 4, 7))

    rule.validate(datetime(2025, 3, 10, 9, 0))

    assert str(rule.to_dict()["until_date"]).startswith("2025-04-07")


def test_weekly_rule_without_until_date_or_count_is_rejected():
    """REQ-010: a rule without a limit is rejected with the limit message."""
    rule = RecurrenceRule(frequency=WEEKLY_FREQUENCY)

    with pytest.raises(ValidationError) as excinfo:
        rule.validate(datetime(2025, 3, 10, 9, 0))

    assert str(excinfo.value) == LIMIT_MESSAGE


def test_weekly_rule_rejects_until_date_before_start():
    """REQ-010: an end date before the start date is rejected."""
    rule = RecurrenceRule(frequency=WEEKLY_FREQUENCY, until_date=date(2025, 3, 9))

    with pytest.raises(ValidationError) as excinfo:
        rule.validate(datetime(2025, 3, 10, 9, 0))

    assert str(excinfo.value) == END_BEFORE_START_MESSAGE


def test_weekly_rule_accepts_until_date_on_the_start_date():
    """REQ-010: an end date equal to the start date is not "before" it."""
    rule = RecurrenceRule(frequency=WEEKLY_FREQUENCY, until_date=date(2025, 3, 10))

    rule.validate(datetime(2025, 3, 10, 9, 0))

    assert rule.to_dict()["frequency"] == WEEKLY_FREQUENCY


def test_weekly_rule_rejects_until_date_and_count_together():
    """REQ-010: the limit is either an end date or a count, not both."""
    rule = RecurrenceRule(
        frequency=WEEKLY_FREQUENCY, until_date=date(2025, 4, 7), count=3
    )

    with pytest.raises(ValidationError):
        rule.validate(datetime(2025, 3, 10, 9, 0))


# ---------------------------------------------------------------------------
# Updates of an existing event
# ---------------------------------------------------------------------------


def test_apply_changes_updates_title_and_keeps_times_and_description():
    """REQ-001: updating the title leaves the other fields untouched."""
    event = build_and_validate(timed_payload(description="Weekly sync"))

    event.apply_changes({"title": "Renamed Sync"})
    event.validate()

    data = event.to_dict()
    assert data["title"] == "Renamed Sync"
    assert data["description"] == "Weekly sync"
    assert as_datetime(data["start"]) == datetime(2025, 3, 10, 10, 0)
    assert as_datetime(data["end"]) == datetime(2025, 3, 10, 11, 0)


def test_apply_changes_rejects_empty_title():
    """REQ-002: an edit to an empty title is rejected with "Title is required"."""
    event = build_and_validate(timed_payload())

    with pytest.raises(ValidationError) as excinfo:
        event.apply_changes({"title": ""})
        event.validate()

    assert str(excinfo.value) == TITLE_REQUIRED_MESSAGE


def test_apply_changes_rejects_title_longer_than_120_characters():
    """REQ-002: an edit to a 121 character title is rejected."""
    event = build_and_validate(timed_payload())

    with pytest.raises(ValidationError) as excinfo:
        event.apply_changes({"title": "t" * 121})
        event.validate()

    assert str(excinfo.value) == TITLE_TOO_LONG_MESSAGE


def test_apply_changes_rejects_invalid_time_range():
    """REQ-003: an edit producing end <= start is rejected."""
    event = build_and_validate(timed_payload())

    with pytest.raises(ValidationError) as excinfo:
        event.apply_changes({"end": "2025-03-10T09:00:00"})
        event.validate()

    assert str(excinfo.value) == END_AFTER_START_MESSAGE


def test_apply_changes_accepts_a_valid_new_time_range():
    """REQ-003: a valid new range is accepted by the updated event."""
    event = build_and_validate(timed_payload())

    event.apply_changes(
        {"start": "2025-03-11T14:00:00", "end": "2025-03-11T15:30:00"}
    )
    event.validate()

    data = event.to_dict()
    assert as_datetime(data["start"]) == datetime(2025, 3, 11, 14, 0)
    assert as_datetime(data["end"]) == datetime(2025, 3, 11, 15, 30)
